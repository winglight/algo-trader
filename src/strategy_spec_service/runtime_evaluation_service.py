"""Use cases for Strategy Spec runtime evaluation."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

from src.llm import LlmService

from .runtime_drift import classify_runtime_drift
from .runtime_evaluation_repository import StrategySpecRuntimeEvaluationRepository
from .runtime_evaluation_schemas import (
    StrategySpecRuntimeBaselineRequest,
    StrategySpecRuntimeBaselineResponse,
    StrategySpecRuntimeDriftResponse,
    StrategySpecRuntimeEvaluationSettings,
    StrategySpecRuntimeReportGenerateRequest,
    StrategySpecRuntimeReportSummary,
)
from .service import StrategySpecService


class StrategySpecRuntimeEvaluationService:
    def __init__(
        self,
        repository: StrategySpecRuntimeEvaluationRepository,
        *,
        spec_service: StrategySpecService,
        llm_service: LlmService | None = None,
    ) -> None:
        self._repository = repository
        self._spec_service = spec_service
        self._llm_service = llm_service

    async def get_settings(self) -> tuple[StrategySpecRuntimeEvaluationSettings, str | None]:
        return await self._repository.load_settings()

    async def save_settings(
        self,
        settings: StrategySpecRuntimeEvaluationSettings,
        *,
        updated_by: str | None = None,
    ) -> tuple[StrategySpecRuntimeEvaluationSettings, str | None]:
        return await self._repository.save_settings(settings, updated_by=updated_by)

    async def get_baseline(self, deployment_id: int) -> StrategySpecRuntimeBaselineResponse:
        baseline = await self._repository.get_baseline(deployment_id=deployment_id)
        if baseline is None:
            return StrategySpecRuntimeBaselineResponse.model_validate(
                {
                    "baselineId": "not_configured",
                    "deploymentId": deployment_id,
                    "packageId": None,
                    "versionId": None,
                    "workflowId": None,
                    "backtestRunId": None,
                    "sourceId": None,
                    "baseline": {},
                    "importedAt": None,
                }
            )
        return StrategySpecRuntimeBaselineResponse.model_validate(baseline)

    async def save_baseline(
        self,
        deployment_id: int,
        payload: StrategySpecRuntimeBaselineRequest,
    ) -> StrategySpecRuntimeBaselineResponse:
        stored = await self._repository.save_baseline(
            {
                "baseline_id": f"baseline_{uuid4().hex[:16]}",
                "deployment_id": deployment_id,
                "package_id": payload.package_id,
                "version_id": payload.version_id,
                "workflow_id": payload.workflow_id,
                "backtest_run_id": payload.backtest_run_id,
                "source_id": payload.source_id,
                "baseline": payload.baseline,
            }
        )
        return StrategySpecRuntimeBaselineResponse.model_validate(stored)

    async def generate_report(
        self,
        payload: StrategySpecRuntimeReportGenerateRequest,
    ) -> StrategySpecRuntimeReportSummary:
        if payload.deployment_id is None:
            raise ValueError("deploymentId is required for MVP runtime evaluation reports")
        settings, _ = await self.get_settings()
        if not settings.enabled:
            raise RuntimeError("SPEC Runtime evaluation is disabled")

        period_start, period_end = self._resolve_period(payload)
        performance = await self._spec_service.get_deployment_performance(
            payload.deployment_id,
            start_time=period_start.isoformat(),
            end_time=period_end.isoformat(),
            orders_page=1,
            orders_page_size=50,
        )
        perf = performance.model_dump(by_alias=True)
        drift = await self._build_drift(payload.deployment_id, perf, settings=settings)
        recommendation = self._recommend(
            perf,
            drift_type=drift.drift_type,
            min_trades=settings.min_paper_trades_for_judgement,
        )
        report = {
            "summary": self._summary(perf, recommendation),
            "performance": perf,
            "drift": drift.model_dump(by_alias=True),
            "llmStatus": "not_requested",
            "llmEvaluation": None,
            "manualActionSuggestions": self._manual_actions(recommendation, drift.drift_type),
            "settings": settings.model_dump(by_alias=True),
        }
        llm_log_id: str | None = None
        if payload.include_llm:
            llm_status, llm_log_id, llm_evaluation, llm_error = await self._evaluate_with_llm(
                payload=payload,
                performance=perf,
                drift=drift.model_dump(by_alias=True),
                recommendation=recommendation,
                settings=settings,
            )
            report["llmStatus"] = llm_status
            report["llmEvaluation"] = llm_evaluation
            if llm_error:
                report["llmError"] = llm_error
        await self._repository.save_daily_performance(
            {
                "performance_id": f"perf_{payload.deployment_id}_{period_start.date().isoformat()}",
                "deployment_id": payload.deployment_id,
                "package_id": str(perf.get("packageId") or payload.package_id or ""),
                "version_id": str(perf.get("versionId") or ""),
                "trade_date": period_start.date().isoformat(),
                "realized_pnl": perf.get("realizedPnl") or 0,
                "unrealized_pnl": perf.get("unrealizedPnl") or 0,
                "total_pnl": perf.get("netPnl") or 0,
                "trade_count": perf.get("tradeCount") or 0,
                "win_rate": perf.get("winRate"),
                "profit_factor": perf.get("profitFactor"),
                "max_drawdown": perf.get("maxDrawdown"),
                "metrics": perf,
            }
        )
        stored = await self._repository.save_report(
            {
                "report_id": f"report_{uuid4().hex[:16]}",
                "deployment_id": payload.deployment_id,
                "package_id": str(perf.get("packageId") or payload.package_id or ""),
                "version_id": str(perf.get("versionId") or ""),
                "period_type": payload.period_type,
                "period_start": period_start.replace(tzinfo=None),
                "period_end": period_end.replace(tzinfo=None),
                "recommendation": recommendation,
                "drift_type": drift.drift_type,
                "llm_log_id": llm_log_id,
                "report": report,
            }
        )
        return StrategySpecRuntimeReportSummary.model_validate(stored)

    async def list_reports(
        self,
        *,
        deployment_id: int | None = None,
        period_type: str | None = None,
        limit: int = 50,
    ) -> tuple[list[StrategySpecRuntimeReportSummary], int]:
        items, total = await self._repository.list_reports(
            deployment_id=deployment_id,
            period_type=period_type,
            limit=limit,
        )
        return [StrategySpecRuntimeReportSummary.model_validate(item) for item in items], total

    async def get_report(self, report_id: str) -> StrategySpecRuntimeReportSummary:
        report = await self._repository.get_report(report_id)
        if report is None:
            raise KeyError(report_id)
        return StrategySpecRuntimeReportSummary.model_validate(report)

    async def get_drift(self, deployment_id: int) -> StrategySpecRuntimeDriftResponse:
        settings, _ = await self.get_settings()
        performance = await self._spec_service.get_deployment_performance(
            deployment_id,
            orders_page=1,
            orders_page_size=20,
        )
        return await self._build_drift(deployment_id, performance.model_dump(by_alias=True), settings=settings)

    async def get_recommendation(self, deployment_id: int) -> tuple[str, str, StrategySpecRuntimeReportSummary | None]:
        items, _ = await self.list_reports(deployment_id=deployment_id, limit=1)
        if items:
            report = items[0]
            return report.recommendation, str(report.report.get("summary") or ""), report
        settings, _ = await self.get_settings()
        performance = await self._spec_service.get_deployment_performance(deployment_id, orders_page=1, orders_page_size=20)
        perf = performance.model_dump(by_alias=True)
        drift = await self._build_drift(deployment_id, perf, settings=settings)
        recommendation = self._recommend(
            perf,
            drift_type=drift.drift_type,
            min_trades=settings.min_paper_trades_for_judgement,
        )
        return recommendation, self._summary(perf, recommendation), None

    def _resolve_period(self, payload: StrategySpecRuntimeReportGenerateRequest) -> tuple[datetime, datetime]:
        if payload.period_start and payload.period_end:
            return self._parse_dt(payload.period_start), self._parse_dt(payload.period_end)
        end = datetime.now(UTC)
        if payload.period_type == "weekly":
            start = end - timedelta(days=7)
        elif payload.period_type == "monthly":
            start = end - timedelta(days=30)
        else:
            start = end - timedelta(days=1)
        return start, end

    def _parse_dt(self, value: str) -> datetime:
        text = value.strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        parsed = datetime.fromisoformat(text)
        return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)

    async def _build_drift(
        self,
        deployment_id: int,
        perf: dict[str, Any],
        *,
        settings: StrategySpecRuntimeEvaluationSettings,
    ) -> StrategySpecRuntimeDriftResponse:
        baseline = await self._repository.get_baseline(deployment_id=deployment_id)
        drift = classify_runtime_drift(
            paper=perf,
            baseline=baseline.get("baseline") if baseline else None,
            thresholds=settings.drift_thresholds,
            min_trades=settings.min_paper_trades_for_judgement,
        )
        return StrategySpecRuntimeDriftResponse(
            deploymentId=deployment_id,
            driftType=str(drift["driftType"]),
            summary=str(drift["summary"]),
            details=dict(drift.get("details") or {}),
        )

    def _recommend(self, perf: dict[str, Any], *, drift_type: str, min_trades: int) -> str:
        trade_count = int(perf.get("tradeCount") or 0)
        if trade_count < min_trades:
            return "observe"
        if drift_type in {"execution_drift", "data_drift", "logic_drift"}:
            return "pause"
        if drift_type in {"signal_drift", "market_drift"}:
            return "optimize"
        net_pnl = float(perf.get("netPnl") or 0)
        profit_factor = perf.get("profitFactor")
        if net_pnl < 0 and profit_factor is not None and float(profit_factor) < 1:
            return "retire"
        return "keep"

    def _summary(self, perf: dict[str, Any], recommendation: str) -> str:
        return (
            f"Deployment performance: netPnL={perf.get('netPnl')}, "
            f"trades={perf.get('tradeCount')}, recommendation={recommendation}."
        )

    def _manual_actions(self, recommendation: str, drift_type: str) -> list[str]:
        if recommendation == "pause":
            return ["Pause the deployment before further paper trading.", f"Investigate {drift_type} evidence."]
        if recommendation == "optimize":
            return ["Review baseline assumptions and tune the strategy before promotion.", f"Compare paper trades against backtest samples for {drift_type}."]
        if recommendation == "retire":
            return ["Retire this deployment candidate unless a clear data or execution defect is found."]
        if recommendation == "keep":
            return ["Keep observing this deployment and continue scheduled reporting."]
        return ["Collect more paper trades before making a promotion or retirement decision."]

    async def _evaluate_with_llm(
        self,
        *,
        payload: StrategySpecRuntimeReportGenerateRequest,
        performance: dict[str, Any],
        drift: dict[str, Any],
        recommendation: str,
        settings: StrategySpecRuntimeEvaluationSettings,
    ) -> tuple[str, str | None, dict[str, Any] | None, str | None]:
        if self._llm_service is None:
            return "llm_not_configured", None, None, "LLM service is not configured"
        module = (
            "strategy_spec_runtime_daily_report"
            if payload.period_type == "daily"
            else "strategy_spec_runtime_periodic_report"
        )
        result = await self._llm_service.run(
            module=module,
            template_id=None,
            variables={
                "periodType": payload.period_type,
                "performance": performance,
                "drift": drift,
                "recommendation": recommendation,
                "settings": settings.model_dump(by_alias=True),
            },
            request_id=str(payload.deployment_id or payload.package_id or "spec-runtime"),
        )
        if not result.ok:
            return "llm_request_failed", result.log_id, None, result.error or "LLM request failed"
        if not isinstance(result.json_payload, dict):
            return "llm_parse_failed", result.log_id, None, "LLM response did not contain a JSON object"
        return "evaluated", result.log_id, dict(result.json_payload), None
