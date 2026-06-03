"""Use cases for Strategy Spec runtime evaluation."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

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
    ) -> None:
        self._repository = repository
        self._spec_service = spec_service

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
            raise KeyError(deployment_id)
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
        recommendation = self._recommend(perf, min_trades=settings.min_paper_trades_for_judgement)
        drift = await self._build_drift(payload.deployment_id, perf)
        report = {
            "summary": self._summary(perf, recommendation),
            "performance": perf,
            "drift": drift.model_dump(by_alias=True),
            "llmStatus": "not_requested" if not payload.include_llm else "not_implemented",
            "settings": settings.model_dump(by_alias=True),
        }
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
        performance = await self._spec_service.get_deployment_performance(
            deployment_id,
            orders_page=1,
            orders_page_size=20,
        )
        return await self._build_drift(deployment_id, performance.model_dump(by_alias=True))

    async def get_recommendation(self, deployment_id: int) -> tuple[str, str, StrategySpecRuntimeReportSummary | None]:
        items, _ = await self.list_reports(deployment_id=deployment_id, limit=1)
        if items:
            report = items[0]
            return report.recommendation, str(report.report.get("summary") or ""), report
        settings, _ = await self.get_settings()
        performance = await self._spec_service.get_deployment_performance(deployment_id, orders_page=1, orders_page_size=20)
        perf = performance.model_dump(by_alias=True)
        recommendation = self._recommend(perf, min_trades=settings.min_paper_trades_for_judgement)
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

    async def _build_drift(self, deployment_id: int, perf: dict[str, Any]) -> StrategySpecRuntimeDriftResponse:
        baseline = await self._repository.get_baseline(deployment_id=deployment_id)
        trade_count = int(perf.get("tradeCount") or 0)
        if trade_count <= 0:
            drift_type = "insufficient_data"
            summary = "No filled trades are available for this deployment in the selected period."
        elif baseline is None:
            drift_type = "baseline_missing"
            summary = "No backtest baseline is configured for this deployment."
        else:
            drift_type = "random_variation"
            summary = "A baseline exists; deterministic drift classification is limited to MVP metrics."
        return StrategySpecRuntimeDriftResponse(
            deploymentId=deployment_id,
            driftType=drift_type,
            summary=summary,
            details={"tradeCount": trade_count, "baselineConfigured": baseline is not None},
        )

    def _recommend(self, perf: dict[str, Any], *, min_trades: int) -> str:
        trade_count = int(perf.get("tradeCount") or 0)
        if trade_count < min_trades:
            return "insufficient_data"
        net_pnl = float(perf.get("netPnl") or 0)
        profit_factor = perf.get("profitFactor")
        if net_pnl < 0 and profit_factor is not None and float(profit_factor) < 1:
            return "pause_suggested"
        return "continue_observation"

    def _summary(self, perf: dict[str, Any], recommendation: str) -> str:
        return (
            f"Deployment performance: netPnL={perf.get('netPnl')}, "
            f"trades={perf.get('tradeCount')}, recommendation={recommendation}."
        )
