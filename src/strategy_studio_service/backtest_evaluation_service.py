"""Use cases for Strategy Studio backtest AI evaluation."""

from __future__ import annotations

from typing import Any, Mapping
from uuid import uuid4

from src.llm import LlmService

from .backtest_evaluation_repository import StudioBacktestAiEvaluationRepository
from .backtest_evaluation_schemas import (
    StudioBacktestAiEvaluationPatchResponse,
    StudioBacktestAiEvaluationGenerateRequest,
    StudioBacktestAiEvaluationManualSaveRequest,
)
from .backtest_runner import StudioBacktestRunner
from .monte_carlo_repository import StudioMonteCarloRepository


class StudioBacktestAiEvaluationService:
    def __init__(
        self,
        repository: StudioBacktestAiEvaluationRepository,
        *,
        runner: StudioBacktestRunner,
        llm_service: LlmService | None = None,
        monte_carlo_repository: StudioMonteCarloRepository | None = None,
    ) -> None:
        self._repository = repository
        self._runner = runner
        self._llm_service = llm_service
        self._monte_carlo_repository = monte_carlo_repository

    async def latest(self, run_id: str) -> dict[str, Any] | None:
        self._runner.get_run(run_id)
        return await self._repository.latest_for_run(run_id)

    async def build_strategy_patch(self, run_id: str) -> StudioBacktestAiEvaluationPatchResponse:
        """Expose only the constrained patch contract produced by the saved evaluation.

        The LLM never receives a write capability.  The Designer applies these
        operations through its normal, validated node-config endpoint and leaves
        the resulting Strategy as an unsaved draft for user review.
        """
        run = self._runner.get_run(run_id)
        evaluation_record = await self._repository.latest_for_run(run_id)
        unavailable = dict(
            runId=run_id,
            workflowId=run.workflow_id,
            workflowVersion=run.workflow_version,
            applicable=False,
        )
        if not evaluation_record or str(evaluation_record.get("status") or "") not in {"evaluated", "manual"}:
            return StudioBacktestAiEvaluationPatchResponse(
                **unavailable,
                reason="No completed AI assessment is available for this backtest.",
            )
        evaluation = evaluation_record.get("evaluation")
        if not isinstance(evaluation, Mapping):
            return StudioBacktestAiEvaluationPatchResponse(
                **unavailable,
                reason="The AI assessment did not contain a structured strategy patch.",
            )
        raw_patch = evaluation.get("workflowPatch")
        if not isinstance(raw_patch, Mapping):
            return StudioBacktestAiEvaluationPatchResponse(
                **unavailable,
                reason="This AI assessment has no strategy patch to review.",
            )
        raw_operations = raw_patch.get("operations")
        if not isinstance(raw_operations, list) or not raw_operations:
            return StudioBacktestAiEvaluationPatchResponse(
                **unavailable,
                reason="The AI strategy patch has no applicable operations.",
            )
        operations: list[dict[str, Any]] = []
        for raw_operation in raw_operations[:20]:
            if not isinstance(raw_operation, Mapping):
                continue
            if str(raw_operation.get("type") or "") != "merge_node_config":
                continue
            node_id = str(raw_operation.get("nodeId") or "").strip()
            config_patch = raw_operation.get("configPatch")
            if not node_id or not isinstance(config_patch, Mapping) or not config_patch:
                continue
            if not all(isinstance(key, str) and key.strip() for key in config_patch):
                continue
            operations.append(
                {
                    "type": "merge_node_config",
                    "nodeId": node_id,
                    "configPatch": dict(config_patch),
                    "reason": str(raw_operation.get("reason") or "AI assessment recommendation"),
                    "evidence": raw_operation.get("evidence"),
                    "source": "backtest_ai_assessment",
                }
            )
        if not operations:
            return StudioBacktestAiEvaluationPatchResponse(
                **unavailable,
                reason="The AI strategy patch contained unsupported or invalid operations.",
            )
        return StudioBacktestAiEvaluationPatchResponse(
            runId=run_id,
            workflowId=run.workflow_id,
            workflowVersion=run.workflow_version,
            applicable=True,
            reason="AI assessment produced a reviewable strategy patch.",
            summary=str(raw_patch.get("summary") or evaluation.get("summary") or "") or None,
            operations=operations,
        )

    async def generate(self, run_id: str, request: StudioBacktestAiEvaluationGenerateRequest) -> dict[str, Any]:
        run = self._runner.get_run(run_id)
        if run.status not in {"completed", "passed"}:
            raise ValueError("Backtest AI evaluation requires a completed run")
        summary = await self._build_input_summary(run_id, include_trades=request.include_trades, include_curves=request.include_curves)
        if self._llm_service is None:
            return await self._repository.save_evaluation(
                evaluation_id=f"bt_eval_{uuid4().hex[:16]}",
                run_id=run_id,
                status="llm_not_configured",
                template_id=request.template_id,
                llm_log_id=None,
                input_summary=summary,
                evaluation=None,
                error_message="LLM service is not configured",
            )
        result = await self._llm_service.run(
            module="strategy_backtest_evaluation",
            template_id=request.template_id,
            variables={"backtest": summary, "monteCarlo": summary.get("monteCarlo")},
            request_id=run_id,
        )
        if not result.ok:
            return await self._repository.save_evaluation(
                evaluation_id=f"bt_eval_{uuid4().hex[:16]}",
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
                evaluation_id=f"bt_eval_{uuid4().hex[:16]}",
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
            evaluation_id=f"bt_eval_{uuid4().hex[:16]}",
            run_id=run_id,
            status="evaluated",
            template_id=request.template_id,
            llm_log_id=result.log_id,
            input_summary=summary,
            evaluation=evaluation,
        )

    async def save_manual(self, run_id: str, request: StudioBacktestAiEvaluationManualSaveRequest) -> dict[str, Any]:
        run = self._runner.get_run(run_id)
        if run.status not in {"completed", "passed"}:
            raise ValueError("Backtest AI evaluation requires a completed run")
        evaluation = dict(request.evaluation)
        self._validate_manual_evaluation(evaluation)
        summary = await self._build_input_summary(run_id, include_trades=40, include_curves=True)
        evaluation.setdefault("runId", run_id)
        evaluation["source"] = "manual"
        return await self._repository.save_evaluation(
            evaluation_id=f"bt_eval_{uuid4().hex[:16]}",
            run_id=run_id,
            status="manual",
            template_id=request.template_id,
            llm_log_id=None,
            input_summary=summary,
            evaluation=evaluation,
        )

    async def _build_input_summary(self, run_id: str, *, include_trades: int, include_curves: bool) -> dict[str, Any]:
        report = await self._runner.get_report_async(run_id)
        trades = (await self._runner.get_trades_async(run_id))[: max(include_trades, 0)]
        curves = await self._runner.get_curves_async(run_id) if include_curves else {}
        monte_carlo = await self._monte_carlo_summary(run_id, report.batch_id)
        return {
            "runId": run_id,
            "workflow": dict(report.workflow),
            "window": dict(report.window),
            "universe": dict(report.universe),
            "execution": dict(report.execution),
            "orders": dict(report.orders),
            "trades": dict(report.trades),
            "exitEngine": dict(report.exit_engine),
            "request": dict(report.request),
            "tradeSample": [item.model_dump(by_alias=True, mode="json") for item in trades],
            "curves": self._summarize_curves(curves),
            "monteCarlo": monte_carlo,
            "notes": list(report.notes),
            "generatedAt": report.generated_at.isoformat(),
        }

    async def _monte_carlo_summary(self, run_id: str, batch_id: str | None) -> dict[str, Any]:
        if self._monte_carlo_repository is None:
            return {"status": "not_configured"}
        backtest_report = await self._monte_carlo_repository.latest_report_for_source("backtest", run_id)
        batch_report = await self._monte_carlo_repository.latest_report_for_source("backtest_batch", batch_id) if batch_id else None
        return {
            "backtest": self._compact_mc_report(backtest_report),
            "batch": self._compact_mc_report(batch_report),
        }

    @staticmethod
    def _compact_mc_report(report: dict[str, Any] | None) -> dict[str, Any] | None:
        if not report:
            return None
        return {
            "analysisId": report.get("analysisId"),
            "verdict": report.get("verdict"),
            "reliabilityScore": report.get("reliabilityScore"),
            "sampleQuality": report.get("sampleQuality"),
            "compareMetrics": report.get("compareMetrics"),
            "overfit": report.get("overfit"),
            "riskOfRuin": report.get("riskOfRuin"),
            "costStress": report.get("costStress"),
        }

    @staticmethod
    def _validate_manual_evaluation(evaluation: Mapping[str, Any]) -> None:
        recommendation = evaluation.get("paperTestRecommendation") or evaluation.get("recommendation")
        if recommendation is not None and not isinstance(recommendation, str):
            raise ValueError("Manual AI evaluation recommendation must be a string")
        confidence = evaluation.get("confidenceScore") or evaluation.get("confidence")
        if confidence is not None:
            try:
                value = float(confidence)
            except (TypeError, ValueError) as exc:
                raise ValueError("Manual AI evaluation confidenceScore must be a number") from exc
            if value < 0 or value > 1:
                raise ValueError("Manual AI evaluation confidenceScore must be between 0 and 1")
        for key in ("strengths", "weaknesses", "riskWarnings", "nextActions"):
            value = evaluation.get(key)
            if value is not None and not isinstance(value, list):
                raise ValueError(f"Manual AI evaluation {key} must be a list")

    @staticmethod
    def _summarize_curves(curves: Mapping[str, Any]) -> dict[str, Any]:
        output: dict[str, Any] = {}
        for key in ("equity", "buyAndHold", "drawdown", "dailyPnl"):
            rows = [item for item in list(curves.get(key) or []) if isinstance(item, Mapping)]
            if not rows:
                output[key] = {"count": 0, "head": [], "tail": []}
                continue
            output[key] = {
                "count": len(rows),
                "head": [dict(item) for item in rows[:3]],
                "tail": [dict(item) for item in rows[-5:]],
            }
        return output
