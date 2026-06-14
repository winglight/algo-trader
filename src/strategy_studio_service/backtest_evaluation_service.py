"""Use cases for Strategy Studio backtest AI evaluation."""

from __future__ import annotations

from typing import Any, Mapping
from uuid import uuid4

from src.llm import LlmService

from .backtest_evaluation_repository import StudioBacktestAiEvaluationRepository
from .backtest_evaluation_schemas import StudioBacktestAiEvaluationGenerateRequest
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

    async def generate(self, run_id: str, request: StudioBacktestAiEvaluationGenerateRequest) -> dict[str, Any]:
        run = self._runner.get_run(run_id)
        if run.status != "completed":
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
            variables={"backtest": summary},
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

    async def _build_input_summary(self, run_id: str, *, include_trades: int, include_curves: bool) -> dict[str, Any]:
        report = self._runner.get_report(run_id)
        trades = self._runner.get_trades(run_id)[: max(include_trades, 0)]
        curves = self._runner.get_curves(run_id) if include_curves else {}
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
