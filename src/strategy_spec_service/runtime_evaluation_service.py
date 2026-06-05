"""Use cases for Strategy Spec runtime evaluation."""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from uuid import uuid4
from zoneinfo import ZoneInfo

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

REPORT_TIMEZONE = "America/New_York"
_REPORT_TZ = ZoneInfo(REPORT_TIMEZONE)
_WEEKDAY_BY_NAME = {
    "MON": 0,
    "TUE": 1,
    "WED": 2,
    "THU": 3,
    "FRI": 4,
    "SAT": 5,
    "SUN": 6,
}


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

        period_start, period_end, period_metadata = self._resolve_period(payload)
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
            "period": period_metadata,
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

    async def generate_scheduled_reports(
        self,
        *,
        now: datetime | None = None,
    ) -> list[StrategySpecRuntimeReportSummary]:
        settings, _ = await self.get_settings()
        if not settings.enabled:
            return []
        periods = self.resolve_due_scheduled_periods(settings, now=now)
        if not periods:
            return []

        deployment_ids = await self._reportable_deployment_ids()
        reports: list[StrategySpecRuntimeReportSummary] = []
        for deployment_id in deployment_ids:
            for period_type, period_start, period_end, _metadata in periods:
                existing = await self._repository.get_report_for_period(
                    deployment_id=deployment_id,
                    period_type=period_type,
                    period_start=period_start.replace(tzinfo=None),
                    period_end=period_end.replace(tzinfo=None),
                )
                if existing is not None:
                    continue
                try:
                    report = await self.generate_report(
                        StrategySpecRuntimeReportGenerateRequest(
                            deploymentId=deployment_id,
                            periodType=period_type,
                            periodStart=period_start.isoformat(),
                            periodEnd=period_end.isoformat(),
                            includeLlm=settings.llm_enabled,
                        )
                    )
                except Exception:
                    # One deployment must not block scheduled reports for others.
                    continue
                reports.append(report)
        return reports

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

    def _resolve_period(self, payload: StrategySpecRuntimeReportGenerateRequest) -> tuple[datetime, datetime, dict[str, Any]]:
        if payload.period_start and payload.period_end:
            start = self._parse_dt(payload.period_start)
            end = self._parse_dt(payload.period_end)
            return start, end, self._period_metadata(payload.period_type, start, end)
        start, end = self.resolve_previous_completed_period(payload.period_type)
        return start, end, self._period_metadata(payload.period_type, start, end)

    @classmethod
    def resolve_previous_completed_period(
        cls,
        period_type: str,
        *,
        now: datetime | None = None,
    ) -> tuple[datetime, datetime]:
        local_now = cls._local_now(now)
        if period_type == "weekly":
            current_week_start = local_now.date() - timedelta(days=local_now.weekday())
            start_date = current_week_start - timedelta(days=7)
            end_date = current_week_start
            return cls._local_date_range_to_utc(start_date, end_date)
        if period_type == "monthly":
            first_of_month = local_now.date().replace(day=1)
            previous_month_last_day = first_of_month - timedelta(days=1)
            start_date = previous_month_last_day.replace(day=1)
            return cls._local_date_range_to_utc(start_date, first_of_month)

        target_date = cls._previous_trading_day(local_now.date())
        return cls._local_date_range_to_utc(target_date, target_date + timedelta(days=1))

    @classmethod
    def resolve_due_scheduled_periods(
        cls,
        settings: StrategySpecRuntimeEvaluationSettings,
        *,
        now: datetime | None = None,
    ) -> list[tuple[str, datetime, datetime, dict[str, Any]]]:
        local_now = cls._local_now(now)
        due_time = cls._parse_report_time(settings.daily_report_time)
        if local_now.time().replace(second=0, microsecond=0) < due_time:
            return []

        due: list[tuple[str, datetime, datetime, dict[str, Any]]] = []
        previous_day = local_now.date() - timedelta(days=1)
        if previous_day.weekday() < 5:
            start, end = cls._local_date_range_to_utc(previous_day, previous_day + timedelta(days=1))
            due.append(("daily", start, end, cls._period_metadata("daily", start, end)))

        weekly_day = _WEEKDAY_BY_NAME.get(settings.weekly_report_day.strip().upper(), 0)
        if local_now.weekday() == weekly_day:
            end_date = local_now.date() - timedelta(days=local_now.weekday())
            start_date = end_date - timedelta(days=7)
            start, end = cls._local_date_range_to_utc(start_date, end_date)
            due.append(("weekly", start, end, cls._period_metadata("weekly", start, end)))

        if local_now.day == 1:
            start, end = cls.resolve_previous_completed_period("monthly", now=local_now)
            due.append(("monthly", start, end, cls._period_metadata("monthly", start, end)))
        return due

    def _parse_dt(self, value: str) -> datetime:
        text = value.strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        parsed = datetime.fromisoformat(text)
        return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)

    @classmethod
    def _local_now(cls, value: datetime | None) -> datetime:
        moment = value or datetime.now(UTC)
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=UTC)
        return moment.astimezone(_REPORT_TZ)

    @staticmethod
    def _parse_report_time(value: str) -> time:
        text = (value or "").strip()
        hour_text, minute_text = text.split(":", 1)
        hour = int(hour_text)
        minute = int(minute_text)
        return time(hour=hour, minute=minute)

    @staticmethod
    def _previous_trading_day(anchor: date) -> date:
        current = anchor - timedelta(days=1)
        while current.weekday() >= 5:
            current -= timedelta(days=1)
        return current

    @staticmethod
    def _local_date_range_to_utc(start_date: date, end_date: date) -> tuple[datetime, datetime]:
        local_start = datetime.combine(start_date, time.min, tzinfo=_REPORT_TZ)
        local_end = datetime.combine(end_date, time.min, tzinfo=_REPORT_TZ)
        return local_start.astimezone(UTC), local_end.astimezone(UTC)

    @staticmethod
    def _period_metadata(period_type: str, period_start: datetime, period_end: datetime) -> dict[str, Any]:
        local_start = period_start.astimezone(_REPORT_TZ)
        local_end = period_end.astimezone(_REPORT_TZ)
        local_end_inclusive = local_end - timedelta(microseconds=1)
        return {
            "periodType": period_type,
            "timezone": REPORT_TIMEZONE,
            "localStart": local_start.isoformat(),
            "localEnd": local_end.isoformat(),
            "localDate": local_start.date().isoformat() if period_type == "daily" else None,
            "localWeekStart": local_start.date().isoformat() if period_type == "weekly" else None,
            "localWeekEnd": local_end_inclusive.date().isoformat() if period_type == "weekly" else None,
            "localMonth": local_start.strftime("%Y-%m") if period_type == "monthly" else None,
        }

    async def _reportable_deployment_ids(self) -> list[int]:
        response = await self._spec_service.list_deployments()
        items = list(getattr(response, "items", []) or [])
        deployment_ids: list[int] = []
        for item in items:
            status = str(getattr(item, "status", "") or "").strip().lower()
            if status != "running":
                continue
            deployment_id = getattr(item, "deployment_id", None)
            if deployment_id is not None:
                deployment_ids.append(int(deployment_id))
        return deployment_ids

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
