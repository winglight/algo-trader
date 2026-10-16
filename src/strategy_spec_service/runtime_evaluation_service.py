"""Use cases for Strategy Spec runtime evaluation."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import statistics
from datetime import UTC, date, datetime, time, timedelta
from typing import Any, Protocol
from collections.abc import Awaitable, Callable
from uuid import uuid4
from zoneinfo import ZoneInfo

from ati_shared_sdk.common.llm_types import LlmRunResult

from .runtime_drift import classify_runtime_drift, requires_immediate_pause
from .runtime_evaluation_repository import StrategySpecRuntimeEvaluationRepository
from .runtime_evaluation_schemas import (
    StrategySpecRuntimeBaselineRequest,
    StrategySpecRuntimeBaselineResponse,
    StrategySpecRuntimeDriftResponse,
    StrategySpecRuntimeEvaluationSettings,
    StrategySpecRuntimePeriodReportGenerateRequest,
    StrategySpecRuntimePeriodReportListItem,
    StrategySpecRuntimePeriodReportPreviewResponse,
    StrategySpecRuntimePeriodReportSummary,
    StrategySpecRuntimeLlmEvaluationPayload,
    StrategySpecRuntimeReportCatalogItem,
    StrategySpecRuntimeManualLlmEvaluationRequest,
    StrategySpecRuntimeReportTaskRunSummary,
    StrategySpecRuntimeReportGenerateRequest,
    StrategySpecRuntimeReportSummary,
)
from .service import StrategySpecService

REPORT_TIMEZONE = "America/New_York"
RUNTIME_PERIOD_DAILY_REPORT_LLM_MODULE = "strategy_spec_runtime_daily_report"
RUNTIME_PERIOD_PERIODIC_REPORT_LLM_MODULE = "strategy_spec_runtime_periodic_report"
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
_POINT_VALUE_BY_ROOT = {
    "MNQ": 2.0,
    "MES": 5.0,
    "M2K": 5.0,
    "MYM": 0.5,
    "NQ": 20.0,
    "ES": 50.0,
    "RTY": 50.0,
    "YM": 5.0,
}
LOGGER = logging.getLogger(__name__)
_PENDING_LLM_STATUSES = {"evaluation_queued", "evaluation_running"}


class RuntimeEvaluationLlmService(Protocol):
    async def run(
        self,
        *,
        module: str,
        variables: dict[str, Any],
        template_id: str | None = None,
        request_id: str | None = None,
    ) -> LlmRunResult:
        ...


class StrategySpecRuntimeEvaluationService:
    def __init__(
        self,
        repository: StrategySpecRuntimeEvaluationRepository,
        *,
        spec_service: StrategySpecService,
        llm_service: RuntimeEvaluationLlmService | None = None,
        on_report_updated: Callable[[str, str], Awaitable[None]] | None = None,
    ) -> None:
        self._repository = repository
        from .deployment_events import DeploymentChanges
        self.settings_changes = getattr(getattr(spec_service, "repository", None), "signals", None) or DeploymentChanges()
        self._spec_service = spec_service
        self._llm_service = llm_service
        self._on_report_updated = on_report_updated
        self._period_llm_tasks: dict[str, asyncio.Task[None]] = {}
        self._report_llm_tasks: dict[str, asyncio.Task[None]] = {}

    async def get_settings(self) -> tuple[StrategySpecRuntimeEvaluationSettings, str | None]:
        return await self._repository.load_settings()

    async def save_settings(
        self,
        settings: StrategySpecRuntimeEvaluationSettings,
        *,
        updated_by: str | None = None,
    ) -> tuple[StrategySpecRuntimeEvaluationSettings, str | None]:
        result = await self._repository.save_settings(settings, updated_by=updated_by)
        self.settings_changes.notify("strategy_spec.evaluation.settings", "default")
        return result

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

    async def preview_period_report(
        self,
        payload: StrategySpecRuntimePeriodReportGenerateRequest,
    ) -> StrategySpecRuntimePeriodReportPreviewResponse:
        period_start, period_end, period = self._resolve_period_range(
            payload.period_type,
            period_start=payload.period_start,
            period_end=payload.period_end,
        )
        deployment_ids = await self._resolve_period_report_deployment_ids(payload.scope)
        strategies = await self._collect_strategy_performance(
            deployment_ids,
            period_start=period_start,
            period_end=period_end,
            package_ids=set(payload.scope.package_ids),
        )
        trade_count = sum(int(item.get("tradeCount") or 0) for item in strategies)
        return StrategySpecRuntimePeriodReportPreviewResponse(
            periodType=payload.period_type,
            period=period,
            dataStatus="has_trades" if trade_count > 0 else "no_trades",
            tradeCount=trade_count,
            strategyCount=len(strategies),
            availableDeploymentIds=[int(item["deploymentId"]) for item in strategies if item.get("deploymentId") is not None],
        )

    async def generate_period_report(
        self,
        payload: StrategySpecRuntimePeriodReportGenerateRequest,
    ) -> StrategySpecRuntimePeriodReportSummary:
        settings, _ = await self.get_settings()
        if not settings.enabled:
            raise RuntimeError("SPEC Runtime evaluation is disabled")
        period_start, period_end, period = self._resolve_period_range(
            payload.period_type,
            period_start=payload.period_start,
            period_end=payload.period_end,
        )
        deployment_ids = await self._resolve_period_report_deployment_ids(payload.scope)
        strategies = await self._collect_strategy_performance(
            deployment_ids,
            period_start=period_start,
            period_end=period_end,
            package_ids=set(payload.scope.package_ids),
        )
        trade_count = sum(int(item.get("tradeCount") or 0) for item in strategies)
        if trade_count <= 0:
            return StrategySpecRuntimePeriodReportSummary(
                reportId=None,
                periodType=payload.period_type,
                period=period,
                periodLabel=str(period.get("label") or ""),
                status="skipped",
                dataStatus="no_trades",
                tradeCount=0,
                strategyCount=len(strategies),
                netPnl=0.0,
                skipReason="No SPEC paper trades in the selected period.",
            )

        overall = self._build_overall(strategies)
        ranked_strategies = self._rank_strategies(strategies, total_net_pnl=float(overall["netPnl"]))
        comparison = await self._build_period_comparison(
            period_type=payload.period_type,
            period_start=period_start.replace(tzinfo=None),
            period=period,
            overall=overall,
            strategies=ranked_strategies,
        )
        execution_quality = self._build_execution_quality_report(
            ranked_strategies,
            period=period,
            period_type=payload.period_type,
        )
        ranked_strategies = [
            {key: value for key, value in item.items() if key != "orders"}
            for item in ranked_strategies
        ]
        local_analysis = self._build_local_analysis(
            overall,
            ranked_strategies,
            min_trades=settings.min_paper_trades_for_judgement,
        )
        llm_evaluation: dict[str, Any] = {
            "status": "not_requested",
            "llmLogId": None,
            "summary": None,
            "strengths": [],
            "weaknesses": [],
            "riskWarnings": [],
            "strategyComments": [],
            "actionPlan": [],
            "finalRecommendation": local_analysis.get("recommendation") or "observe",
            "confidenceScore": None,
            "error": None,
        }
        final_recommendation = str(
            llm_evaluation.get("finalRecommendation")
            or local_analysis.get("recommendation")
            or "observe"
        )
        report_id = f"spec_report_{uuid4().hex[:16]}"
        report = {
            "reportId": report_id,
            "schemaVersion": "spec-runtime-report-v1",
            "periodType": payload.period_type,
            "period": period,
            "status": "completed",
            "dataStatus": "has_trades",
            "scope": payload.scope.model_dump(by_alias=True),
            "overall": overall,
            "strategies": ranked_strategies,
            "comparison": comparison,
            "localAnalysis": local_analysis,
            "llmEvaluation": llm_evaluation,
            "appendix": {
                "settings": settings.model_dump(by_alias=True),
                "generatedFromDeploymentIds": deployment_ids,
                "executionQuality": execution_quality,
            },
        }
        stored = await self._repository.save_period_report(
            {
                "report_id": report_id,
                "schema_version": "spec-runtime-report-v1",
                "period_type": payload.period_type,
                "period_start": period_start.replace(tzinfo=None),
                "period_end": period_end.replace(tzinfo=None),
                "timezone": REPORT_TIMEZONE,
                "status": "completed",
                "data_status": "has_trades",
                "trade_count": int(overall["tradeCount"]),
                "strategy_count": len(ranked_strategies),
                "net_pnl": float(overall["netPnl"]),
                "final_recommendation": final_recommendation,
                "llm_status": llm_evaluation.get("status"),
                "llm_log_id": llm_evaluation.get("llmLogId"),
                "report": report,
            }
        )
        return StrategySpecRuntimePeriodReportSummary.model_validate(stored)

    async def list_period_reports(
        self,
        *,
        period_type: str | None = None,
        limit: int = 50,
    ) -> tuple[list[StrategySpecRuntimePeriodReportListItem], int]:
        items, total = await self._repository.list_period_reports(
            period_type=period_type,
            limit=limit,
        )
        return [StrategySpecRuntimePeriodReportListItem.model_validate(item) for item in items], total

    async def list_report_catalog(
        self,
        *,
        category: str | None = None,
        period_type: str | None = None,
        strategy: str | None = None,
        limit: int = 10,
        offset: int = 0,
    ) -> tuple[list[StrategySpecRuntimeReportCatalogItem], int, list[str]]:
        period_items, _ = await self.list_period_reports(limit=200)
        evaluation_items, _ = await self.list_reports(limit=200)
        catalog: list[dict[str, Any]] = []
        strategies: set[str] = set()
        for item in period_items:
            names = self._catalog_strategy_names(item.strategies)
            strategies.update(names)
            period_label = self._catalog_period_label(
                item.period_type,
                period=item.period,
                fallback=item.period_label or item.report_id,
            )
            catalog.append(
                {
                    "id": f"spec_runtime:{item.report_id}",
                    "reportId": item.report_id,
                    "category": "spec_runtime",
                    "detailType": "period",
                    "periodType": item.period_type,
                    "periodLabel": period_label,
                    "title": "SPEC Runtime Performance",
                    "subtitle": f"{item.status} · {item.data_status} · {item.trade_count} trades",
                    "metric": f"${item.net_pnl:,.2f} · {item.strategy_count} strategies",
                    "createdAt": item.created_at,
                    "strategyNames": names,
                }
            )
            quality = item.execution_quality or {}
            daily = quality.get("dailyReport") if isinstance(quality.get("dailyReport"), dict) else {}
            daily_summary = daily.get("summary") if isinstance(daily.get("summary"), dict) else {}
            weekly = quality.get("weeklyTrendReport") if isinstance(quality.get("weeklyTrendReport"), dict) else {}
            weekly_summary = weekly.get("summary") if isinstance(weekly.get("summary"), dict) else {}
            if item.period_type == "daily":
                catalog.append(
                    {
                        "id": f"daily_execution_quality:{item.report_id}",
                        "reportId": item.report_id,
                        "category": "daily_execution_quality",
                        "detailType": "period",
                        "periodType": item.period_type,
                        "periodLabel": period_label,
                        "title": "Daily Execution Quality",
                        "subtitle": "Order Runner Exit Protection vs actual adverse fill",
                        "metric": f"{self._fmt_number(daily_summary.get('protectedExitCount'))} protected / {self._fmt_number(daily_summary.get('exitOrderCount'))} exits",
                        "createdAt": item.created_at,
                        "strategyNames": names,
                    }
                )
            if item.period_type == "weekly":
                catalog.append(
                    {
                        "id": f"weekly_execution_trend:{item.report_id}",
                        "reportId": item.report_id,
                        "category": "weekly_execution_trend",
                        "detailType": "period",
                        "periodType": item.period_type,
                        "periodLabel": period_label,
                        "title": "Weekly Exit Execution Trend",
                        "subtitle": "Trigger breach and post-trigger adverse movement by day and timeframe",
                        "metric": f"{self._fmt_number(weekly_summary.get('estimatedSavedPointsVsUnprotected'))} estimated saved pts",
                        "createdAt": item.created_at,
                        "strategyNames": names,
                    }
                )
            if item.period_type == "monthly":
                catalog.append(
                    {
                        "id": f"monthly_execution_trend:{item.report_id}",
                        "reportId": item.report_id,
                        "category": "monthly_execution_trend",
                        "detailType": "period",
                        "periodType": item.period_type,
                        "periodLabel": period_label,
                        "title": "Monthly Exit Execution Trend",
                        "subtitle": "Trigger breach and post-trigger adverse movement by day and timeframe",
                        "metric": f"{self._fmt_number(weekly_summary.get('estimatedSavedPointsVsUnprotected'))} estimated saved pts",
                        "createdAt": item.created_at,
                        "strategyNames": names,
                    }
                )
        for item in evaluation_items:
            report = item.report or {}
            report_period = report.get("period") if isinstance(report.get("period"), dict) else {}
            period_label = self._catalog_period_label(
                item.period_type,
                period=report_period,
                period_start=item.period_start,
                period_end=item.period_end,
                fallback=f"{item.period_start[:10]} - {item.period_end[:10]}",
            )
            perf = report.get("performance") if isinstance(report.get("performance"), dict) else {}
            strategy_name = str(perf.get("strategyName") or item.package_id or item.deployment_id or "").strip()
            names = [strategy_name] if strategy_name else []
            strategies.update(names)
            catalog.append(
                {
                    "id": f"spec_evaluation:{item.report_id}",
                    "reportId": item.report_id,
                    "category": "spec_evaluation",
                    "detailType": "evaluation",
                    "periodType": item.period_type,
                    "periodLabel": period_label,
                    "title": "SPEC Evaluation Report",
                    "subtitle": f"{item.recommendation} · {item.drift_type or 'no_drift_type'}",
                    "metric": f"deployment {item.deployment_id or '—'}",
                    "createdAt": item.created_at,
                    "strategyNames": names,
                }
            )
        normalized_category = str(category or "all").strip()
        normalized_period = str(period_type or "all").strip()
        normalized_strategy = str(strategy or "all").strip()
        filtered = [
            item for item in catalog
            if (normalized_category == "all" or item["category"] == normalized_category)
            and (normalized_period == "all" or item["periodType"] == normalized_period)
            and (normalized_strategy == "all" or normalized_strategy in item["strategyNames"])
        ]
        start = max(0, int(offset))
        size = max(1, min(int(limit), 50))
        page = filtered[start:start + size]
        return [StrategySpecRuntimeReportCatalogItem.model_validate(item) for item in page], len(filtered), sorted(strategies)

    def _catalog_period_label(
        self,
        period_type: str,
        *,
        period: dict[str, Any],
        fallback: str,
        period_start: str | None = None,
        period_end: str | None = None,
    ) -> str:
        if period_type == "monthly":
            local_month = period.get("localMonth")
            if isinstance(local_month, str) and local_month.strip():
                return local_month
        if period_type == "daily":
            local_date = period.get("localDate")
            if isinstance(local_date, str) and local_date.strip():
                return local_date
        trading_dates = [
            str(item)
            for item in period.get("tradingDates", [])
            if isinstance(item, str) and item.strip()
        ]
        if period_type == "weekly" and trading_dates:
            return f"{trading_dates[0]} - {trading_dates[-1]}"
        if period_start and period_end:
            start = self._parse_dt(period_start).astimezone(_REPORT_TZ)
            end = self._parse_dt(period_end).astimezone(_REPORT_TZ)
            dates: list[str] = []
            current = start.date()
            while current < end.date():
                if period_type != "weekly" or current.weekday() < 5:
                    dates.append(current.isoformat())
                current += timedelta(days=1)
            if period_type == "weekly" and dates:
                return f"{dates[0]} - {dates[-1]}"
            if period_type == "daily" and dates:
                return dates[0]
            if period_type == "monthly":
                return start.strftime("%Y-%m")
        return fallback

    async def get_period_report(self, report_id: str) -> StrategySpecRuntimePeriodReportSummary:
        report = await self._repository.get_period_report(report_id)
        if report is None:
            raise KeyError(report_id)
        if str(report.get("llmStatus") or "") in _PENDING_LLM_STATUSES:
            self._schedule_period_llm_evaluation(report_id)
        strategies = list(report.get("strategies") or [])
        if any(isinstance(item, dict) and not item.get("strategyVersions") for item in strategies):
            period = dict(report.get("period") or {})
            period_start = self._parse_dt(str(period.get("periodStart") or ""))
            period_end = self._parse_dt(str(period.get("periodEnd") or ""))
            deployment_ids = [
                int(item["deploymentId"])
                for item in strategies
                if isinstance(item, dict) and item.get("deploymentId") is not None
            ]
            current_rows = await self._collect_strategy_performance(
                deployment_ids,
                period_start=period_start,
                period_end=period_end,
                package_ids=set(),
            )
            versions_by_deployment = {
                int(item["deploymentId"]): item.get("strategyVersions") or []
                for item in current_rows
                if item.get("deploymentId") is not None
            }
            report["strategies"] = [
                {
                    **item,
                    "strategyVersions": versions_by_deployment.get(int(item["deploymentId"]), []),
                }
                if isinstance(item, dict) and item.get("deploymentId") is not None and not item.get("strategyVersions")
                else item
                for item in strategies
            ]
        return StrategySpecRuntimePeriodReportSummary.model_validate(report)

    async def evaluate_period_report_with_llm(
        self,
        report_id: str,
    ) -> StrategySpecRuntimePeriodReportSummary:
        current = await self._repository.get_period_report(report_id)
        report = await self._repository.get_period_report_payload(report_id)
        if current is None or report is None:
            raise KeyError(report_id)
        enriched = await self.get_period_report(report_id)
        report["strategies"] = enriched.strategies
        local_analysis = dict(report.get("localAnalysis") or {})
        evaluation = await self._evaluate_period_report_with_llm(
            period_type=str(report.get("periodType") or current.get("periodType") or "daily"),
            period=dict(report.get("period") or {}),
            overall=dict(report.get("overall") or {}),
            strategies=list(report.get("strategies") or []),
            comparison=dict(report.get("comparison") or {}),
            local_analysis=local_analysis,
        )
        llm_status = str(evaluation.get("status") or "llm_request_failed")
        final_recommendation = str(
            evaluation.get("finalRecommendation")
            or local_analysis.get("recommendation")
            or current.get("finalRecommendation")
            or "observe"
        )
        report["llmEvaluation"] = evaluation
        report["llmStatus"] = llm_status
        report["finalRecommendation"] = final_recommendation
        updated = await self._repository.update_period_report_manual_llm_evaluation(
            report_id=report_id,
            final_recommendation=final_recommendation,
            llm_status=llm_status,
            llm_log_id=evaluation.get("llmLogId"),
            report=report,
        )
        if updated is None:
            raise KeyError(report_id)
        return StrategySpecRuntimePeriodReportSummary.model_validate(updated)

    async def request_period_report_llm_evaluation(
        self,
        report_id: str,
    ) -> StrategySpecRuntimePeriodReportSummary:
        current = await self._repository.get_period_report(report_id)
        report = await self._repository.get_period_report_payload(report_id)
        if current is None or report is None:
            raise KeyError(report_id)
        llm_status = str(current.get("llmStatus") or "")
        if llm_status in _PENDING_LLM_STATUSES:
            self._schedule_period_llm_evaluation(report_id)
            return StrategySpecRuntimePeriodReportSummary.model_validate(current)

        local_analysis = dict(report.get("localAnalysis") or {})
        report["llmStatus"] = "evaluation_queued"
        report["llmEvaluation"] = self._pending_period_llm_evaluation(
            status="evaluation_queued",
            final_recommendation=str(
                current.get("finalRecommendation")
                or local_analysis.get("recommendation")
                or "observe"
            ),
        )
        queued_report, queued = await self._repository.queue_period_report_llm_evaluation(
            report_id=report_id,
            report=report,
        )
        if queued_report is None:
            raise KeyError(report_id)
        if queued:
            self._schedule_period_llm_evaluation(report_id)
        return StrategySpecRuntimePeriodReportSummary.model_validate(queued_report)

    async def resume_pending_llm_evaluations(self) -> None:
        can_resume = getattr(
            self._llm_service,
            "can_run_without_request_context",
            None,
        )
        if callable(can_resume) and not can_resume():
            LOGGER.info(
                "Pending SPEC Runtime LLM evaluations will resume on the next "
                "authenticated report request"
            )
            return
        period_report_ids = (
            await self._repository.list_pending_period_report_llm_evaluations()
        )
        for report_id in period_report_ids:
            self._schedule_period_llm_evaluation(report_id)
        report_ids = await self._repository.list_pending_report_llm_evaluations()
        for report_id in report_ids:
            self._schedule_report_llm_evaluation(report_id)

    async def shutdown(self) -> None:
        tasks = [
            *self._period_llm_tasks.values(),
            *self._report_llm_tasks.values(),
        ]
        self._period_llm_tasks.clear()
        self._report_llm_tasks.clear()
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    def _schedule_period_llm_evaluation(self, report_id: str) -> None:
        current = self._period_llm_tasks.get(report_id)
        if current is not None and not current.done():
            return
        task = asyncio.create_task(
            self._run_period_llm_evaluation(report_id),
            name=f"strategy-spec-period-llm-evaluation:{report_id}",
        )
        self._period_llm_tasks[report_id] = task
        task.add_done_callback(
            lambda completed, queued_report_id=report_id: self._period_llm_task_done(
                queued_report_id,
                completed,
            )
        )

    def _schedule_report_llm_evaluation(self, report_id: str) -> None:
        current = self._report_llm_tasks.get(report_id)
        if current is not None and not current.done():
            return
        task = asyncio.create_task(
            self._run_report_llm_evaluation(report_id),
            name=f"strategy-spec-report-llm-evaluation:{report_id}",
        )
        self._report_llm_tasks[report_id] = task
        task.add_done_callback(
            lambda completed, queued_report_id=report_id: self._report_llm_task_done(
                queued_report_id,
                completed,
            )
        )

    def _period_llm_task_done(
        self,
        report_id: str,
        task: asyncio.Task[None],
    ) -> None:
        if self._period_llm_tasks.get(report_id) is task:
            self._period_llm_tasks.pop(report_id, None)
        if task.cancelled():
            return
        error = task.exception()
        if error is not None:
            LOGGER.error(
                "SPEC Runtime report LLM evaluation task failed for %s",
                report_id,
                exc_info=(type(error), error, error.__traceback__),
            )

    def _report_llm_task_done(
        self,
        report_id: str,
        task: asyncio.Task[None],
    ) -> None:
        if self._report_llm_tasks.get(report_id) is task:
            self._report_llm_tasks.pop(report_id, None)
        if task.cancelled():
            return
        error = task.exception()
        if error is not None:
            LOGGER.error(
                "SPEC Runtime legacy report LLM evaluation task failed for %s",
                report_id,
                exc_info=(type(error), error, error.__traceback__),
            )

    async def _run_period_llm_evaluation(self, report_id: str) -> None:
        try:
            await self._update_period_llm_pending_status(
                report_id,
                status="evaluation_running",
            )
            await self.evaluate_period_report_with_llm(report_id)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            LOGGER.exception(
                "Failed to evaluate SPEC Runtime report %s with LLM",
                report_id,
            )
            await self._persist_period_llm_task_failure(report_id, exc)
        if self._on_report_updated is not None:
            await self._on_report_updated(report_id, "period")

    async def _run_report_llm_evaluation(self, report_id: str) -> None:
        try:
            await self._update_report_llm_pending_status(
                report_id,
                status="evaluation_running",
            )
            await self.evaluate_report_with_llm(report_id)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            LOGGER.exception(
                "Failed to evaluate legacy SPEC Runtime report %s with LLM",
                report_id,
            )
            await self._persist_report_llm_task_failure(report_id, exc)
        if self._on_report_updated is not None:
            await self._on_report_updated(report_id, "evaluation")

    async def _update_report_llm_pending_status(
        self,
        report_id: str,
        *,
        status: str,
    ) -> None:
        current = await self._repository.get_report(report_id)
        if current is None:
            raise KeyError(report_id)
        report = dict(current.get("report") or {})
        report["llmStatus"] = status
        report["llmEvaluation"] = None
        report.pop("llmError", None)
        updated = await self._repository.update_report_manual_llm_evaluation(
            report_id=report_id,
            recommendation=str(current.get("recommendation") or "observe"),
            llm_log_id=None,
            report=report,
        )
        if updated is None:
            raise KeyError(report_id)

    async def _persist_report_llm_task_failure(
        self,
        report_id: str,
        error: Exception,
    ) -> None:
        current = await self._repository.get_report(report_id)
        if current is None:
            return
        report = dict(current.get("report") or {})
        report["llmStatus"] = "llm_request_failed"
        report["llmEvaluation"] = None
        report["llmError"] = str(error) or type(error).__name__
        await self._repository.update_report_manual_llm_evaluation(
            report_id=report_id,
            recommendation=str(current.get("recommendation") or "observe"),
            llm_log_id=None,
            report=report,
        )

    async def _update_period_llm_pending_status(
        self,
        report_id: str,
        *,
        status: str,
    ) -> None:
        current = await self._repository.get_period_report(report_id)
        report = await self._repository.get_period_report_payload(report_id)
        if current is None or report is None:
            raise KeyError(report_id)
        local_analysis = dict(report.get("localAnalysis") or {})
        final_recommendation = str(
            current.get("finalRecommendation")
            or local_analysis.get("recommendation")
            or "observe"
        )
        report["llmStatus"] = status
        report["llmEvaluation"] = self._pending_period_llm_evaluation(
            status=status,
            final_recommendation=final_recommendation,
        )
        updated = await self._repository.update_period_report_manual_llm_evaluation(
            report_id=report_id,
            final_recommendation=final_recommendation,
            llm_status=status,
            llm_log_id=None,
            report=report,
        )
        if updated is None:
            raise KeyError(report_id)

    async def _persist_period_llm_task_failure(
        self,
        report_id: str,
        error: Exception,
    ) -> None:
        current = await self._repository.get_period_report(report_id)
        report = await self._repository.get_period_report_payload(report_id)
        if current is None or report is None:
            return
        local_analysis = dict(report.get("localAnalysis") or {})
        final_recommendation = str(
            current.get("finalRecommendation")
            or local_analysis.get("recommendation")
            or "observe"
        )
        report["llmStatus"] = "llm_request_failed"
        report["llmEvaluation"] = {
            **self._pending_period_llm_evaluation(
                status="llm_request_failed",
                final_recommendation=final_recommendation,
            ),
            "error": str(error) or type(error).__name__,
        }
        await self._repository.update_period_report_manual_llm_evaluation(
            report_id=report_id,
            final_recommendation=final_recommendation,
            llm_status="llm_request_failed",
            llm_log_id=None,
            report=report,
        )

    @staticmethod
    def _pending_period_llm_evaluation(
        *,
        status: str,
        final_recommendation: str,
    ) -> dict[str, Any]:
        return {
            "status": status,
            "llmLogId": None,
            "summary": None,
            "strengths": [],
            "weaknesses": [],
            "riskWarnings": [],
            "strategyComments": [],
            "actionPlan": [],
            "finalRecommendation": final_recommendation,
            "confidenceScore": None,
            "error": None,
        }

    async def save_period_report_manual_llm_evaluation(
        self,
        report_id: str,
        payload: StrategySpecRuntimeManualLlmEvaluationRequest,
    ) -> StrategySpecRuntimePeriodReportSummary:
        task = self._period_llm_tasks.pop(report_id, None)
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        current = await self._repository.get_period_report(report_id)
        if current is None:
            raise KeyError(report_id)
        report = await self._repository.get_period_report_payload(report_id)
        if report is None:
            raise KeyError(report_id)
        evaluation = self._manual_llm_payload(payload)
        report["llmStatus"] = "manual_evaluated"
        report["llmEvaluation"] = evaluation
        report["finalRecommendation"] = payload.recommendation
        updated = await self._repository.update_period_report_manual_llm_evaluation(
            report_id=report_id,
            final_recommendation=payload.recommendation,
            llm_status="manual_evaluated",
            llm_log_id=None,
            report=report,
        )
        if updated is None:
            raise KeyError(report_id)
        return StrategySpecRuntimePeriodReportSummary.model_validate(updated)

    async def list_task_runs(self, *, limit: int = 50) -> tuple[list[StrategySpecRuntimeReportTaskRunSummary], int]:
        items, total = await self._repository.list_task_runs(limit=limit)
        return [StrategySpecRuntimeReportTaskRunSummary.model_validate(item) for item in items], total

    async def run_scheduled_reports_with_log(
        self,
        *,
        now: datetime | None = None,
    ) -> list[StrategySpecRuntimePeriodReportSummary | StrategySpecRuntimeReportSummary]:
        started_at = datetime.now(UTC)
        generated_reports: list[StrategySpecRuntimePeriodReportSummary | StrategySpecRuntimeReportSummary] = []
        run_details: dict[str, Any] = {"reports": [], "skipped": [], "errors": []}
        try:
            generated_reports, run_details = await self._generate_scheduled_reports_with_details(now=now)
        except Exception as exc:
            completed_at = datetime.now(UTC)
            details = {
                **run_details,
                "error": str(exc),
            }
            await self._repository.save_task_run(
                {
                    "run_id": f"sched_{uuid4().hex[:16]}",
                    "trigger_type": "scheduled",
                    "status": "failed",
                    "started_at": started_at.replace(tzinfo=None),
                    "completed_at": completed_at.replace(tzinfo=None),
                    "generated_count": len(generated_reports),
                    "skipped_count": len(run_details.get("skipped") or []),
                    "error_count": 1 + len(run_details.get("errors") or []),
                    "llm_log_ids": [],
                    "details": details,
                }
            )
            raise

        should_log_run = bool(
            generated_reports
            or run_details.get("claimedPeriods")
            or run_details.get("errors")
        )
        if not should_log_run:
            return generated_reports

        completed_at = datetime.now(UTC)
        llm_log_ids = [report.llm_log_id for report in generated_reports if report.llm_log_id]
        details = {
            **run_details,
            "error": None,
        }
        await self._repository.save_task_run(
            {
                "run_id": f"sched_{uuid4().hex[:16]}",
                "trigger_type": "scheduled",
                "status": "completed",
                "started_at": started_at.replace(tzinfo=None),
                "completed_at": completed_at.replace(tzinfo=None),
                "generated_count": len(generated_reports),
                "skipped_count": len(run_details.get("skipped") or []),
                "error_count": len(run_details.get("errors") or []),
                "llm_log_ids": llm_log_ids,
                "details": details,
            }
        )
        return generated_reports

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
            include_all_versions=True,
        )
        perf = performance.model_dump(by_alias=True)
        recent_orders = list(perf.get("recentOrders") or [])
        orders_total = int(perf.get("ordersTotal") or len(recent_orders))
        next_page = 2
        while len(recent_orders) < orders_total:
            page = await self._spec_service.get_deployment_performance(
                payload.deployment_id,
                start_time=period_start.isoformat(),
                end_time=period_end.isoformat(),
                orders_page=next_page,
                orders_page_size=200,
                include_all_versions=True,
            )
            page_orders = list(page.model_dump(by_alias=True).get("recentOrders") or [])
            if not page_orders:
                break
            recent_orders.extend(page_orders)
            next_page += 1
        perf["recentOrders"] = recent_orders
        perf["strategyName"] = perf.get("packageName") or perf.get("packageKey")
        perf["strategyVersions"] = await self._resolve_order_strategy_versions(recent_orders)
        if int(perf.get("tradeCount") or 0) <= 0:
            raise RuntimeError("No SPEC paper trades in the selected period; report generation skipped")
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
                "llm_log_id": None,
                "report": report,
            }
        )
        return StrategySpecRuntimeReportSummary.model_validate(stored)

    async def generate_scheduled_reports(
        self,
        *,
        now: datetime | None = None,
    ) -> list[StrategySpecRuntimePeriodReportSummary | StrategySpecRuntimeReportSummary]:
        reports, _details = await self._generate_scheduled_reports_with_details(now=now)
        return reports

    async def _generate_scheduled_reports_with_details(
        self,
        *,
        now: datetime | None = None,
    ) -> tuple[list[StrategySpecRuntimePeriodReportSummary | StrategySpecRuntimeReportSummary], dict[str, Any]]:
        settings, _ = await self.get_settings()
        details: dict[str, Any] = {"reports": [], "skipped": [], "errors": [], "claimedPeriods": []}
        if not settings.enabled:
            details["skipped"].append({"reason": "evaluation_disabled"})
            return [], details
        periods = self.resolve_due_scheduled_periods(settings, now=now)
        if not periods:
            return [], details

        claimed_periods: list[tuple[str, datetime, datetime, dict[str, Any]]] = []
        for period_type, period_start, period_end, metadata in periods:
            claimed = await self._repository.claim_scheduled_execution(
                trigger_type="scheduled",
                period_type=period_type,
                period_start=period_start.replace(tzinfo=None),
                period_end=period_end.replace(tzinfo=None),
            )
            if not claimed:
                continue
            claimed_periods.append((period_type, period_start, period_end, metadata))
            details["claimedPeriods"].append(
                {
                    "periodType": period_type,
                    "periodStart": period_start.isoformat(),
                    "periodEnd": period_end.isoformat(),
                    "metadata": metadata,
                }
            )
        if not claimed_periods:
            return [], details

        reports: list[StrategySpecRuntimePeriodReportSummary | StrategySpecRuntimeReportSummary] = []
        for period_type, period_start, period_end, _metadata in claimed_periods:
            try:
                report = await self.generate_period_report(
                    StrategySpecRuntimePeriodReportGenerateRequest(
                        periodType=period_type,
                        periodStart=period_start.isoformat(),
                        periodEnd=period_end.isoformat(),
                        includeLlm=False,
                    )
                )
            except RuntimeError as exc:
                details["errors"].append(
                    {
                        "reportType": "period",
                        "periodType": period_type,
                        "periodStart": period_start.isoformat(),
                        "periodEnd": period_end.isoformat(),
                        "reason": "runtime_error",
                        "message": str(exc),
                    }
                )
                continue
            except Exception as exc:
                details["errors"].append(
                    {
                        "reportType": "period",
                        "periodType": period_type,
                        "periodStart": period_start.isoformat(),
                        "periodEnd": period_end.isoformat(),
                        "reason": "unexpected_error",
                        "message": str(exc),
                    }
                )
                continue

            if report.status == "skipped" or not report.report_id:
                release = getattr(self._repository, "release_scheduled_execution", None)
                if release is not None:
                    await release(
                        trigger_type="scheduled",
                        period_type=period_type,
                        period_start=period_start.replace(tzinfo=None),
                        period_end=period_end.replace(tzinfo=None),
                    )
                details["skipped"].append(
                    {
                        "reportType": "period",
                        "periodType": report.period_type,
                        "periodStart": period_start.isoformat(),
                        "periodEnd": period_end.isoformat(),
                        "reason": "no_trades",
                        "message": report.skip_reason,
                    }
                )
                continue

            reports.append(report)
            details["reports"].append(
                {
                    "reportType": "period",
                    "reportId": report.report_id,
                    "periodType": report.period_type,
                    "periodLabel": report.period_label,
                    "periodStart": period_start.isoformat(),
                    "periodEnd": period_end.isoformat(),
                    "llmLogId": report.llm_log_id,
                    "llmStatus": report.llm_status,
                    "reportPath": f"/spec/runtime/reports/{report.report_id}",
                    "pagePath": f"/reports?periodType={report.period_type}&reportId={report.report_id}",
                }
            )
            deployment_ids = await self._resolve_period_report_deployment_ids(
                StrategySpecRuntimePeriodReportGenerateRequest().scope
            )
            for deployment_id in deployment_ids:
                try:
                    evaluation_report = await self.generate_report(
                        StrategySpecRuntimeReportGenerateRequest(
                            periodType=period_type,
                            periodStart=period_start.isoformat(),
                            periodEnd=period_end.isoformat(),
                            deploymentId=deployment_id,
                            includeLlm=False,
                        )
                    )
                except RuntimeError as exc:
                    details["skipped"].append(
                        {
                            "reportType": "evaluation",
                            "deploymentId": deployment_id,
                            "periodType": period_type,
                            "periodStart": period_start.isoformat(),
                            "periodEnd": period_end.isoformat(),
                            "reason": "no_trades",
                            "message": str(exc),
                        }
                    )
                    continue
                except Exception as exc:
                    details["errors"].append(
                        {
                            "reportType": "evaluation",
                            "deploymentId": deployment_id,
                            "periodType": period_type,
                            "periodStart": period_start.isoformat(),
                            "periodEnd": period_end.isoformat(),
                            "reason": "unexpected_error",
                            "message": str(exc),
                        }
                    )
                    continue

                reports.append(evaluation_report)
                details["reports"].append(
                    {
                        "reportType": "evaluation",
                        "reportId": evaluation_report.report_id,
                        "deploymentId": deployment_id,
                        "periodType": evaluation_report.period_type,
                        "periodLabel": f"{evaluation_report.period_start[:10]} - {evaluation_report.period_end[:10]}",
                        "periodStart": period_start.isoformat(),
                        "periodEnd": period_end.isoformat(),
                        "llmLogId": evaluation_report.llm_log_id,
                        "llmStatus": (evaluation_report.report or {}).get("llmStatus"),
                        "reportPath": f"/spec/runtime/evaluation/reports/{evaluation_report.report_id}",
                        "pagePath": f"/reports?periodType={evaluation_report.period_type}&reportId={evaluation_report.report_id}",
                    }
                )
        return reports, details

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
        report_payload = dict(report.get("report") or {})
        if str(report_payload.get("llmStatus") or "") in _PENDING_LLM_STATUSES:
            self._schedule_report_llm_evaluation(report_id)
        performance = dict(report_payload.get("performance") or {})
        if not performance.get("strategyVersions") and report.get("deploymentId") is not None:
            rows = await self._collect_strategy_performance(
                [int(report["deploymentId"])],
                period_start=self._parse_dt(str(report.get("periodStart") or "")),
                period_end=self._parse_dt(str(report.get("periodEnd") or "")),
                package_ids=set(),
            )
            if rows:
                performance["strategyName"] = performance.get("packageName") or rows[0].get("strategyName")
                performance["strategyVersions"] = rows[0].get("strategyVersions") or []
                report_payload["performance"] = performance
                report["report"] = report_payload
        return StrategySpecRuntimeReportSummary.model_validate(report)

    async def evaluate_report_with_llm(self, report_id: str) -> StrategySpecRuntimeReportSummary:
        current = await self._repository.get_report(report_id)
        if current is None:
            raise KeyError(report_id)
        enriched = await self.get_report(report_id)
        report = dict(enriched.report)
        llm_status, llm_log_id, evaluation, llm_error = await self._evaluate_saved_report_with_llm(
            period_type=str(current.get("periodType") or "daily"),
            report=report,
            request_id=report_id,
        )
        report["llmStatus"] = llm_status
        report["llmEvaluation"] = evaluation
        if llm_error:
            report["llmError"] = llm_error
        else:
            report.pop("llmError", None)
        recommendation = str(
            (evaluation or {}).get("recommendation")
            or current.get("recommendation")
            or "observe"
        )
        updated = await self._repository.update_report_manual_llm_evaluation(
            report_id=report_id,
            recommendation=recommendation,
            llm_log_id=llm_log_id,
            report=report,
        )
        if updated is None:
            raise KeyError(report_id)
        return StrategySpecRuntimeReportSummary.model_validate(updated)

    async def request_report_llm_evaluation(
        self,
        report_id: str,
    ) -> StrategySpecRuntimeReportSummary:
        current = await self._repository.get_report(report_id)
        if current is None:
            raise KeyError(report_id)
        report = dict(current.get("report") or {})
        llm_status = str(report.get("llmStatus") or "")
        if llm_status in _PENDING_LLM_STATUSES:
            self._schedule_report_llm_evaluation(report_id)
            return StrategySpecRuntimeReportSummary.model_validate(current)
        report["llmStatus"] = "evaluation_queued"
        report["llmEvaluation"] = None
        report.pop("llmError", None)
        queued_report, queued = await self._repository.queue_report_llm_evaluation(
            report_id=report_id,
            report=report,
        )
        if queued_report is None:
            raise KeyError(report_id)
        if queued:
            self._schedule_report_llm_evaluation(report_id)
        return StrategySpecRuntimeReportSummary.model_validate(queued_report)

    async def save_report_manual_llm_evaluation(
        self,
        report_id: str,
        payload: StrategySpecRuntimeManualLlmEvaluationRequest,
    ) -> StrategySpecRuntimeReportSummary:
        task = self._report_llm_tasks.pop(report_id, None)
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        current = await self._repository.get_report(report_id)
        if current is None:
            raise KeyError(report_id)
        report = dict(current.get("report") or {})
        evaluation = self._manual_llm_payload(payload)
        report["llmStatus"] = "manual_evaluated"
        report["llmEvaluation"] = evaluation
        report.pop("llmError", None)
        updated = await self._repository.update_report_manual_llm_evaluation(
            report_id=report_id,
            recommendation=payload.recommendation,
            llm_log_id=None,
            report=report,
        )
        if updated is None:
            raise KeyError(report_id)
        return StrategySpecRuntimeReportSummary.model_validate(updated)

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
        for trading_day in cls._recent_trading_days(local_now.date(), lookback_days=7):
            start, end = cls._local_date_range_to_utc(trading_day, trading_day + timedelta(days=1))
            due.append(("daily", start, end, cls._period_metadata("daily", start, end)))

        weekly_day = _WEEKDAY_BY_NAME.get(settings.weekly_report_day.strip().upper(), 0)
        if local_now.weekday() == weekly_day:
            end_date = local_now.date() - timedelta(days=local_now.weekday())
            start_date = end_date - timedelta(days=7)
            start, end = cls._local_date_range_to_utc(start_date, end_date)
            due.append(("weekly", start, end, cls._period_metadata("weekly", start, end)))

        if cls._is_monthly_report_due(local_now.date(), settings.monthly_report_day):
            if settings.monthly_report_day.strip().upper() == "LAST_TRADING_DAY" and local_now.day != 1:
                first_of_month = local_now.date().replace(day=1)
                next_month = (first_of_month.replace(day=28) + timedelta(days=4)).replace(day=1)
                start, end = cls._local_date_range_to_utc(first_of_month, next_month)
            else:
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

    @classmethod
    def _recent_trading_days(cls, anchor: date, *, lookback_days: int) -> list[date]:
        days: list[date] = []
        current = anchor - timedelta(days=1)
        stop = anchor - timedelta(days=max(1, lookback_days))
        while current >= stop:
            if current.weekday() < 5:
                days.append(current)
            current -= timedelta(days=1)
        return days

    @classmethod
    def _is_monthly_report_due(cls, local_date: date, setting: str) -> bool:
        text = str(setting or "").strip().upper()
        if text == "LAST_TRADING_DAY":
            if local_date.day == 1:
                return True
            if local_date.weekday() >= 5:
                return False
            next_trading_day = local_date + timedelta(days=1)
            while next_trading_day.weekday() >= 5:
                next_trading_day += timedelta(days=1)
            return next_trading_day.month != local_date.month
        if text in {"", "FIRST_DAY"}:
            return local_date.day == 1
        try:
            day = int(text)
        except ValueError:
            return local_date.day == 1
        return local_date.day == max(1, min(day, 31))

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

    def _resolve_period_range(
        self,
        period_type: str,
        *,
        period_start: str | None,
        period_end: str | None,
    ) -> tuple[datetime, datetime, dict[str, Any]]:
        if period_start and period_end:
            start = self._parse_dt(period_start)
            end = self._parse_dt(period_end)
        else:
            start, end = self.resolve_previous_completed_period(period_type)
        metadata = self._period_metadata(period_type, start, end)
        local_start = start.astimezone(_REPORT_TZ)
        local_end = end.astimezone(_REPORT_TZ)
        trading_dates: list[str] = []
        current = local_start.date()
        end_date = local_end.date()
        while current < end_date:
            if current.weekday() < 5:
                trading_dates.append(current.isoformat())
            current += timedelta(days=1)
        label = local_start.date().isoformat()
        if period_type == "weekly":
            label = (
                f"{trading_dates[0]} - {trading_dates[-1]}"
                if trading_dates
                else local_start.date().isoformat()
            )
        elif period_type == "monthly":
            label = local_start.strftime("%Y-%m")
        return start, end, {
            **metadata,
            "label": label,
            "periodStart": start.isoformat(),
            "periodEnd": end.isoformat(),
            "tradingDates": trading_dates,
        }

    async def _resolve_period_report_deployment_ids(self, scope: Any) -> list[int]:
        explicit_ids = [int(item) for item in getattr(scope, "deployment_ids", []) or []]
        if explicit_ids:
            return explicit_ids
        statuses = {
            str(item).strip().lower()
            for item in (getattr(scope, "statuses", None) or ["running"])
            if str(item).strip()
        }
        response = await self._spec_service.list_deployments()
        items = list(getattr(response, "items", []) or [])
        deployment_ids: list[int] = []
        for item in items:
            status = str(getattr(item, "status", "") or "").strip().lower()
            if statuses and status not in statuses:
                continue
            deployment_id = getattr(item, "deployment_id", None)
            if deployment_id is not None:
                deployment_ids.append(int(deployment_id))
        return deployment_ids

    async def _collect_strategy_performance(
        self,
        deployment_ids: list[int],
        *,
        period_start: datetime,
        period_end: datetime,
        package_ids: set[str],
    ) -> list[dict[str, Any]]:
        async def load_one(deployment_id: int) -> dict[str, Any] | None:
            try:
                performance = await self._spec_service.get_deployment_performance(
                    deployment_id,
                    start_time=period_start.isoformat(),
                    end_time=period_end.isoformat(),
                    orders_page=1,
                    orders_page_size=200,
                    include_all_versions=True,
                )
            except KeyError:
                return None
            payload = performance.model_dump(by_alias=True)
            recent_orders = list(payload.get("recentOrders") or [])
            orders_total = int(payload.get("ordersTotal") or len(recent_orders))
            next_page = 2
            while len(recent_orders) < orders_total:
                page = await self._spec_service.get_deployment_performance(
                    deployment_id,
                    start_time=period_start.isoformat(),
                    end_time=period_end.isoformat(),
                    orders_page=next_page,
                    orders_page_size=200,
                    include_all_versions=True,
                )
                page_payload = page.model_dump(by_alias=True)
                page_orders = list(page_payload.get("recentOrders") or [])
                if not page_orders:
                    break
                recent_orders.extend(page_orders)
                next_page += 1
            package_id = str(payload.get("packageId") or "")
            if package_ids and package_id not in package_ids:
                return None
            symbol = None
            for order in recent_orders:
                if isinstance(order, dict) and order.get("symbol"):
                    symbol = str(order["symbol"])
                    break
            gross_profit = 0.0
            gross_loss = 0.0
            largest_win = 0.0
            largest_loss = 0.0
            for order in recent_orders:
                if not isinstance(order, dict):
                    continue
                pnl = float(order.get("realizedPnl") or 0.0)
                if pnl > 0:
                    gross_profit += pnl
                    largest_win = max(largest_win, pnl)
                elif pnl < 0:
                    gross_loss += abs(pnl)
                    largest_loss = min(largest_loss, pnl)
            return {
                "deploymentId": payload.get("deploymentId"),
                "packageId": payload.get("packageId"),
                "versionId": payload.get("versionId"),
                "packageKey": payload.get("packageKey"),
                "strategyName": payload.get("packageName") or payload.get("packageKey") or f"Deployment {deployment_id}",
                "versionLabel": payload.get("versionLabel"),
                "strategyVersions": await self._resolve_order_strategy_versions(recent_orders),
                "status": payload.get("deploymentStatus"),
                "symbol": symbol,
                "tradeCount": int(payload.get("tradeCount") or 0),
                "filledOrderCount": int(payload.get("filledOrderCount") or 0),
                "netPnl": float(payload.get("netPnl") or 0.0),
                "realizedPnl": float(payload.get("realizedPnl") or 0.0),
                "unrealizedPnl": float(payload.get("unrealizedPnl") or 0.0),
                "commission": float(payload.get("commission") or 0.0),
                "winRate": payload.get("winRate"),
                "profitFactor": payload.get("profitFactor"),
                "maxDrawdown": payload.get("maxDrawdown"),
                "sharpe": payload.get("sharpe"),
                "grossProfit": gross_profit,
                "grossLoss": gross_loss,
                "largestWin": largest_win,
                "largestLoss": largest_loss,
                "byDay": payload.get("byDay") or [],
                "orders": recent_orders,
            }

        loaded = await asyncio.gather(*(load_one(deployment_id) for deployment_id in deployment_ids))
        return [item for item in loaded if item is not None]

    async def _resolve_order_strategy_versions(self, orders: list[Any]) -> list[dict[str, Any]]:
        counts: dict[int, int] = {}
        for order in orders:
            if not isinstance(order, dict):
                continue
            version_id = self._coerce_positive_int(order.get("packageVersionId"))
            if version_id is None:
                continue
            counts[version_id] = counts.get(version_id, 0) + 1
        if not counts:
            return []
        version_ids = sorted(counts)
        versions = await asyncio.gather(*(self._spec_service.get_version(version_id) for version_id in version_ids))
        output: list[dict[str, Any]] = []
        for version_id, version in zip(version_ids, versions):
            if version is None:
                output.append({"versionId": version_id, "versionLabel": None, "orderCount": counts[version_id]})
                continue
            payload = version.model_dump(by_alias=True)
            output.append(
                {
                    "versionId": version_id,
                    "versionLabel": payload.get("remoteVersionLabel") or payload.get("versionLabel"),
                    "localVersionLabel": payload.get("versionLabel"),
                    "orderCount": counts[version_id],
                }
            )
        return output

    @staticmethod
    def _coerce_positive_int(value: Any) -> int | None:
        try:
            parsed = int(value)
        except (TypeError, ValueError):
            return None
        return parsed if parsed > 0 else None

    def _build_overall(self, strategies: list[dict[str, Any]]) -> dict[str, Any]:
        trade_count = sum(int(item.get("tradeCount") or 0) for item in strategies)
        net_pnl = sum(float(item.get("netPnl") or 0.0) for item in strategies)
        realized_pnl = sum(float(item.get("realizedPnl") or 0.0) for item in strategies)
        unrealized_pnl = sum(float(item.get("unrealizedPnl") or 0.0) for item in strategies)
        commission = sum(float(item.get("commission") or 0.0) for item in strategies)
        gross_profit = sum(float(item.get("grossProfit") or 0.0) for item in strategies)
        gross_loss = sum(float(item.get("grossLoss") or 0.0) for item in strategies)
        weighted_wins = sum(float(item.get("winRate") or 0.0) * int(item.get("tradeCount") or 0) for item in strategies)
        win_rate = (weighted_wins / trade_count) if trade_count > 0 else None
        profit_factor = (gross_profit / gross_loss) if gross_loss > 0 else None
        max_drawdown_values = [float(item.get("maxDrawdown")) for item in strategies if item.get("maxDrawdown") is not None]
        max_drawdown = min(max_drawdown_values) if max_drawdown_values else None
        average_win = gross_profit / max(1, sum(1 for item in strategies if float(item.get("grossProfit") or 0.0) > 0))
        average_loss = -(gross_loss / max(1, sum(1 for item in strategies if float(item.get("grossLoss") or 0.0) > 0)))
        return {
            "tradeCount": trade_count,
            "activeStrategyCount": len(strategies),
            "tradedStrategyCount": sum(1 for item in strategies if int(item.get("tradeCount") or 0) > 0),
            "netPnl": net_pnl,
            "realizedPnl": realized_pnl,
            "unrealizedPnl": unrealized_pnl,
            "commission": commission,
            "grossProfit": gross_profit,
            "grossLoss": -gross_loss,
            "winRate": self._finite_or_none(win_rate),
            "profitFactor": self._finite_or_none(profit_factor),
            "expectancy": (net_pnl / trade_count) if trade_count > 0 else None,
            "averageWin": average_win if gross_profit > 0 else None,
            "averageLoss": average_loss if gross_loss > 0 else None,
            "maxDrawdown": max_drawdown,
            "largestWin": max((float(item.get("largestWin") or 0.0) for item in strategies), default=0.0),
            "largestLoss": min((float(item.get("largestLoss") or 0.0) for item in strategies), default=0.0),
            "riskRewardRatio": (average_win / abs(average_loss)) if gross_profit > 0 and gross_loss > 0 else None,
        }

    def _rank_strategies(self, strategies: list[dict[str, Any]], *, total_net_pnl: float) -> list[dict[str, Any]]:
        ranked = sorted(strategies, key=lambda item: float(item.get("netPnl") or 0.0), reverse=True)
        output: list[dict[str, Any]] = []
        for index, item in enumerate(ranked, start=1):
            trade_count = int(item.get("tradeCount") or 0)
            net_pnl = float(item.get("netPnl") or 0.0)
            profit_factor = item.get("profitFactor")
            max_drawdown = item.get("maxDrawdown")
            warnings: list[str] = []
            if max_drawdown is not None and float(max_drawdown) < 0 and abs(float(max_drawdown)) > max(abs(net_pnl), 1.0):
                warnings.append("drawdown_exceeds_period_pnl")
            if trade_count < 5:
                warnings.append("small_sample")
            rating = "neutral"
            if net_pnl > 0 and profit_factor is not None and float(profit_factor) >= 1.5:
                rating = "strong"
            elif net_pnl < 0 and profit_factor is not None and float(profit_factor) < 1:
                rating = "weak"
            output.append(
                {
                    **item,
                    "rank": index,
                    "contributionPct": (net_pnl / total_net_pnl) if total_net_pnl else None,
                    "expectancy": (net_pnl / trade_count) if trade_count > 0 else None,
                    "localRating": rating,
                    "warnings": warnings,
                }
            )
        return output

    async def _build_period_comparison(
        self,
        *,
        period_type: str,
        period_start: datetime,
        period: dict[str, Any],
        overall: dict[str, Any],
        strategies: list[dict[str, Any]],
    ) -> dict[str, Any]:
        previous = await self._repository.get_latest_period_report_before(
            period_type=period_type,
            period_start=period_start,
        )
        previous_overall = previous.get("overall") if previous else {}
        previous_period = None
        if previous and isinstance(previous_overall, dict):
            previous_period = {
                "reportId": previous.get("reportId"),
                "periodLabel": previous.get("periodLabel"),
                "netPnlDelta": float(overall.get("netPnl") or 0.0) - float(previous_overall.get("netPnl") or 0.0),
                "tradeCountDelta": int(overall.get("tradeCount") or 0) - int(previous_overall.get("tradeCount") or 0),
                "winRateDelta": self._delta(overall.get("winRate"), previous_overall.get("winRate")),
                "profitFactorDelta": self._delta(overall.get("profitFactor"), previous_overall.get("profitFactor")),
                "maxDrawdownDelta": self._delta(overall.get("maxDrawdown"), previous_overall.get("maxDrawdown")),
            }
        daily_map: dict[str, dict[str, Any]] = {}
        for item in strategies:
            for day in item.get("byDay") or []:
                if not isinstance(day, dict):
                    continue
                date_key = str(day.get("date") or "")
                bucket = daily_map.setdefault(
                    date_key,
                    {
                        "date": date_key,
                        "tradeCount": 0,
                        "netPnl": 0.0,
                        "winningStrategyCount": 0,
                        "losingStrategyCount": 0,
                    },
                )
                day_pnl = float(day.get("netPnl") or 0.0)
                bucket["tradeCount"] = int(bucket["tradeCount"]) + int(day.get("tradeCount") or 0)
                bucket["netPnl"] = float(bucket["netPnl"]) + day_pnl
                if day_pnl > 0:
                    bucket["winningStrategyCount"] = int(bucket["winningStrategyCount"]) + 1
                elif day_pnl < 0:
                    bucket["losingStrategyCount"] = int(bucket["losingStrategyCount"]) + 1
        daily_breakdown = [daily_map[key] for key in sorted(daily_map)]
        return {
            "previousPeriod": previous_period,
            "dailyBreakdown": daily_breakdown,
            "weeklyBreakdown": self._build_weekly_breakdown(daily_breakdown) if period_type == "monthly" else [],
            "strategyRanking": {
                "topContributors": strategies[:3],
                "bottomContributors": list(reversed(strategies[-3:])),
                "mostStable": sorted(strategies, key=lambda item: abs(float(item.get("maxDrawdown") or 0.0)))[:3],
                "highestDrawdown": sorted(strategies, key=lambda item: float(item.get("maxDrawdown") or 0.0))[:3],
            },
            "periodLabel": period.get("label"),
        }

    def _build_weekly_breakdown(self, daily_breakdown: list[dict[str, Any]]) -> list[dict[str, Any]]:
        buckets: dict[str, dict[str, Any]] = {}
        for day in daily_breakdown:
            try:
                parsed = date.fromisoformat(str(day.get("date")))
            except ValueError:
                continue
            week_start = parsed - timedelta(days=parsed.weekday())
            key = week_start.isoformat()
            bucket = buckets.setdefault(key, {"weekStart": key, "tradeCount": 0, "netPnl": 0.0})
            bucket["tradeCount"] = int(bucket["tradeCount"]) + int(day.get("tradeCount") or 0)
            bucket["netPnl"] = float(bucket["netPnl"]) + float(day.get("netPnl") or 0.0)
        return [buckets[key] for key in sorted(buckets)]

    @classmethod
    def _build_execution_quality_report(
        cls,
        strategies: list[dict[str, Any]],
        *,
        period: dict[str, Any],
        period_type: str,
    ) -> dict[str, Any]:
        rows: list[dict[str, Any]] = []
        for strategy in strategies:
            for order in strategy.get("orders") or []:
                if not isinstance(order, dict):
                    continue
                parsed = cls._execution_quality_order(order, strategy)
                if parsed is not None:
                    rows.append(parsed)
        rows.sort(key=lambda item: str(item.get("executedAt") or ""))
        return {
            "schemaVersion": "order-runner-execution-quality-v1",
            "periodType": period_type,
            "periodLabel": period.get("label"),
            "generatedAt": datetime.now(UTC).isoformat(),
            "dailyReport": {
                "category": "order_runner_execution_quality",
                "title": "Daily Execution Quality",
                "summary": cls._summarize_execution_quality(rows),
                "byStrategy": cls._group_execution_quality(rows, "strategyDisplayName"),
                "byRule": cls._group_execution_quality(rows, "eeRuleId"),
                "byOrderSpec": cls._group_execution_quality(rows, "orderSpecId"),
                "orders": rows[:200],
            },
            "weeklyTrendReport": {
                "category": "order_runner_weekly_trend",
                "title": "Weekly Exit Execution Trend",
                "summary": cls._summarize_execution_quality(rows),
                "byDay": cls._group_execution_quality(rows, "day"),
                "byTriggerTimeframe": cls._group_execution_quality(rows, "monitorTimeframe"),
                "byProtection": cls._group_execution_quality(rows, "protectionBucket"),
                "failureTop": cls._top_execution_failures(rows),
            },
        }

    @classmethod
    def _execution_quality_order(cls, order: dict[str, Any], strategy: dict[str, Any]) -> dict[str, Any] | None:
        metadata = order.get("metadata") if isinstance(order.get("metadata"), dict) else {}
        notes = str(metadata.get("notes") or "")
        position_effect = str(metadata.get("positionEffect") or "").upper()
        intent_type = str(order.get("intentType") or "").lower()
        protected = "OrderRunner ExitProtection" in notes or isinstance(metadata.get("orderRunnerExitProtection"), dict)
        is_exit = (
            intent_type == "exit"
            or position_effect in {"CLOSE", "EXIT"}
            or "EXIT_POSITION" in notes
            or protected
        )
        if not is_exit:
            return None
        avg_fill = cls._num(order.get("avgFillPrice"))
        target = cls._first_num(notes, (r"target threshold\s+(-?\d+(?:\.\d+)?)", r"target=(-?\d+(?:\.\d+)?)"))
        breach = cls._first_num(notes, (r"breach\s+(-?\d+(?:\.\d+)?)\s+points",))
        side_text = cls._first_text(notes, (r"\b(LONG|SHORT)\b",))
        actual_adverse = None
        if avg_fill is not None and target is not None and side_text:
            raw_adverse = target - avg_fill if side_text == "LONG" else avg_fill - target
            actual_adverse = max(0.0, raw_adverse)
        post_trigger_adverse = None
        if actual_adverse is not None and breach is not None:
            post_trigger_adverse = max(0.0, actual_adverse - breach)
        symbol = str(order.get("symbol") or strategy.get("symbol") or "")
        point_value = cls._point_value(symbol)
        quantity = cls._num(order.get("filledQuantity")) or cls._num(order.get("quantity")) or 0.0
        fallback_used = cls._first_text(notes, (r"fallbackUsed=([^;\s]+)",))
        status = cls._first_text(notes, (r"status=([^;\s]+)",))
        monitor_timeframe = (
            cls._first_text(notes, (r"monitorTimeframe=([^;\s]+)", r"timeframe\[[^\]]*monitor=([^;\]\s]+)"))
            or "realtime"
        )
        order_spec_id = (
            str(metadata.get("orderSpecId") or "").strip()
            or cls._first_text(notes, (r"spec=([^;\s]+)",))
            or "unspecified"
        )
        ee_rule_id = (
            str(metadata.get("eeRuleId") or "").strip()
            or cls._first_text(notes, (r"eeRuleId=([^;\s]+)", r"ruleId=([^;\s]+)",))
            or "unspecified"
        )
        executed_at = str(order.get("executedAt") or order.get("updatedAt") or "")
        strategy_name = str(strategy.get("strategyName") or metadata.get("strategyName") or metadata.get("strategy") or "Unknown")
        order_version_id = cls._coerce_positive_int(order.get("packageVersionId"))
        version_label = next(
            (
                str(item.get("versionLabel") or "").strip()
                for item in strategy.get("strategyVersions") or []
                if isinstance(item, dict)
                and cls._coerce_positive_int(item.get("versionId")) == order_version_id
                and str(item.get("versionLabel") or "").strip()
            ),
            None,
        )
        return {
            "orderId": order.get("orderId"),
            "symbol": symbol,
            "strategyName": strategy_name,
            "strategyVersionId": order_version_id,
            "strategyVersionLabel": version_label,
            "strategyDisplayName": f"{strategy_name} · {version_label}" if version_label else strategy_name,
            "deploymentId": strategy.get("deploymentId"),
            "orderSpecId": order_spec_id,
            "eeRuleId": ee_rule_id,
            "sideContext": side_text,
            "targetPrice": target,
            "avgFillPrice": avg_fill,
            "breachPoints": breach,
            "actualAdversePoints": actual_adverse,
            "postTriggerAdversePoints": post_trigger_adverse,
            "estimatedAdverseValue": (actual_adverse * point_value * quantity) if actual_adverse is not None else None,
            "quantity": quantity,
            "protected": protected,
            "protectionBucket": "protected" if protected else "unprotected",
            "fallbackUsed": str(fallback_used or "").lower() == "true",
            "runnerStatus": status or "not_recorded",
            "monitorTimeframe": monitor_timeframe,
            "executedAt": executed_at or None,
            "day": executed_at[:10] if len(executed_at) >= 10 else "unknown",
        }

    @classmethod
    def _summarize_execution_quality(cls, rows: list[dict[str, Any]]) -> dict[str, Any]:
        protected = [item for item in rows if item.get("protected")]
        unprotected = [item for item in rows if not item.get("protected")]
        actual_values = cls._values(rows, "actualAdversePoints")
        breach_values = cls._values(rows, "breachPoints")
        post_trigger_values = cls._values(rows, "postTriggerAdversePoints")
        protected_actual = cls._values(protected, "actualAdversePoints")
        unprotected_actual = cls._values(unprotected, "actualAdversePoints")
        protected_avg = statistics.fmean(protected_actual) if protected_actual else None
        unprotected_avg = statistics.fmean(unprotected_actual) if unprotected_actual else None
        estimated_saved_points = None
        if protected_avg is not None and unprotected_avg is not None:
            estimated_saved_points = max(0.0, unprotected_avg - protected_avg) * len(protected)
        return {
            "exitOrderCount": len(rows),
            "protectedExitCount": len(protected),
            "unprotectedExitCount": len(unprotected),
            "protectionRate": (len(protected) / len(rows)) if rows else None,
            "avgBreachPoints": statistics.fmean(breach_values) if breach_values else None,
            "medianBreachPoints": statistics.median(breach_values) if breach_values else None,
            "avgActualAdversePoints": statistics.fmean(actual_values) if actual_values else None,
            "medianActualAdversePoints": statistics.median(actual_values) if actual_values else None,
            "avgPostTriggerAdversePoints": statistics.fmean(post_trigger_values) if post_trigger_values else None,
            "protectedAvgActualAdversePoints": protected_avg,
            "unprotectedAvgActualAdversePoints": unprotected_avg,
            "estimatedSavedPointsVsUnprotected": estimated_saved_points,
            "fallbackCount": sum(1 for item in rows if item.get("fallbackUsed")),
            "notFilledOrUnknownRunnerCount": sum(1 for item in rows if str(item.get("runnerStatus") or "").lower() not in {"filled", "submitted"}),
            "measuredOrderCount": len(actual_values),
        }

    @classmethod
    def _group_execution_quality(cls, rows: list[dict[str, Any]], key: str) -> list[dict[str, Any]]:
        buckets: dict[str, list[dict[str, Any]]] = {}
        for item in rows:
            bucket_key = str(item.get(key) or "unknown")
            buckets.setdefault(bucket_key, []).append(item)
        grouped = [
            {
                "key": bucket_key,
                **cls._summarize_execution_quality(items),
            }
            for bucket_key, items in buckets.items()
        ]
        return sorted(grouped, key=lambda item: (-int(item.get("exitOrderCount") or 0), str(item.get("key") or "")))

    @staticmethod
    def _top_execution_failures(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        counts: dict[str, int] = {}
        for item in rows:
            if item.get("fallbackUsed"):
                counts["fallback_used"] = counts.get("fallback_used", 0) + 1
            status_text = str(item.get("runnerStatus") or "not_recorded").lower()
            if status_text not in {"filled", "submitted"}:
                counts[f"runner_status:{status_text}"] = counts.get(f"runner_status:{status_text}", 0) + 1
            if item.get("actualAdversePoints") is None:
                counts["missing_target_or_fill"] = counts.get("missing_target_or_fill", 0) + 1
        return [
            {"code": key, "count": count}
            for key, count in sorted(counts.items(), key=lambda item: (-item[1], item[0]))[:8]
        ]

    @staticmethod
    def _values(rows: list[dict[str, Any]], key: str) -> list[float]:
        values: list[float] = []
        for item in rows:
            value = item.get(key)
            if isinstance(value, (int, float)) and value == value:
                values.append(float(value))
        return values

    @staticmethod
    def _num(value: Any) -> float | None:
        try:
            parsed = float(value)
        except (TypeError, ValueError):
            return None
        return parsed if parsed == parsed else None

    @classmethod
    def _first_num(cls, text: str, patterns: tuple[str, ...]) -> float | None:
        for pattern in patterns:
            match = re.search(pattern, text)
            if match:
                return cls._num(match.group(1))
        return None

    @staticmethod
    def _first_text(text: str, patterns: tuple[str, ...]) -> str | None:
        for pattern in patterns:
            match = re.search(pattern, text)
            if match:
                value = str(match.group(1)).strip()
                return value or None
        return None

    @staticmethod
    def _point_value(symbol: str) -> float:
        root = re.sub(r"[^A-Za-z]", "", symbol or "").upper()
        return _POINT_VALUE_BY_ROOT.get(root, 1.0)

    @staticmethod
    def _catalog_strategy_names(strategies: list[dict[str, Any]]) -> list[str]:
        names = {
            str(item.get("strategyName") or "").strip()
            for item in strategies
            if isinstance(item, dict) and str(item.get("strategyName") or "").strip()
        }
        return sorted(names)

    @staticmethod
    def _fmt_number(value: Any) -> str:
        try:
            parsed = float(value)
        except (TypeError, ValueError):
            return "—"
        if parsed != parsed:
            return "—"
        return f"{parsed:,.2f}".rstrip("0").rstrip(".")

    def _build_local_analysis(
        self,
        overall: dict[str, Any],
        strategies: list[dict[str, Any]],
        *,
        min_trades: int,
    ) -> dict[str, Any]:
        findings: list[dict[str, str]] = []
        risk_warnings: list[dict[str, str]] = []
        trade_count = int(overall.get("tradeCount") or 0)
        net_pnl = float(overall.get("netPnl") or 0.0)
        profit_factor = overall.get("profitFactor")
        if trade_count < min_trades:
            risk_warnings.append({"severity": "warning", "code": "insufficient_sample", "message": "Trade sample is below the configured judgement threshold."})
        if net_pnl > 0:
            findings.append({"severity": "info", "code": "positive_net_pnl", "message": "Net PnL is positive for the selected period."})
        elif net_pnl < 0:
            risk_warnings.append({"severity": "warning", "code": "negative_net_pnl", "message": "Net PnL is negative for the selected period."})
        weak_count = sum(1 for item in strategies if item.get("localRating") == "weak")
        if weak_count:
            risk_warnings.append({"severity": "warning", "code": "weak_strategy_count", "message": f"{weak_count} strategy rows are rated weak by local rules."})
        recommendation = "observe"
        rating = "mixed"
        if trade_count >= min_trades and net_pnl > 0 and profit_factor is not None and float(profit_factor) >= 1.2 and not risk_warnings:
            recommendation = "keep"
            rating = "strong"
        elif trade_count >= min_trades and net_pnl < 0 and profit_factor is not None and float(profit_factor) < 1:
            recommendation = "optimize"
            rating = "weak"
        return {
            "rating": rating,
            "recommendation": recommendation,
            "findings": findings,
            "riskWarnings": risk_warnings,
            "sampleQuality": {
                "tradeCount": trade_count,
                "minTradeThreshold": min_trades,
                "status": "sufficient" if trade_count >= min_trades else "insufficient",
            },
        }

    async def _evaluate_period_report_with_llm(
        self,
        *,
        period_type: str,
        period: dict[str, Any],
        overall: dict[str, Any],
        strategies: list[dict[str, Any]],
        comparison: dict[str, Any],
        local_analysis: dict[str, Any],
    ) -> dict[str, Any]:
        if self._llm_service is None:
            return {"status": "llm_not_configured", "llmLogId": None, "summary": None, "strengths": [], "weaknesses": [], "riskWarnings": [], "strategyComments": [], "actionPlan": [], "finalRecommendation": local_analysis.get("recommendation") or "observe", "confidenceScore": None, "error": "LLM service is not configured"}
        module = (
            RUNTIME_PERIOD_DAILY_REPORT_LLM_MODULE
            if period_type == "daily"
            else RUNTIME_PERIOD_PERIODIC_REPORT_LLM_MODULE
        )
        result = await self._llm_service.run(
            module=module,
            template_id=None,
            variables={
                "periodType": period_type,
                "outputSchema": "SpecRuntimeReportLlmEvaluationV1",
                "files": [
                    self._json_attachment(
                        "current_report.json",
                        {
                            "schemaVersion": "spec-runtime-report-v1",
                            "periodType": period_type,
                            "period": period,
                            "overall": overall,
                            "strategies": strategies,
                            "comparison": comparison,
                            "localAnalysis": local_analysis,
                        },
                    )
                ],
            },
            request_id=f"spec-runtime-period-report-{period_type}",
        )
        if not result.ok:
            return {"status": "llm_request_failed", "llmLogId": result.log_id, "summary": None, "strengths": [], "weaknesses": [], "riskWarnings": [], "strategyComments": [], "actionPlan": [], "finalRecommendation": local_analysis.get("recommendation") or "observe", "confidenceScore": None, "error": result.error or "LLM request failed"}
        if not isinstance(result.json_payload, dict):
            return {"status": "llm_parse_failed", "llmLogId": result.log_id, "summary": None, "strengths": [], "weaknesses": [], "riskWarnings": [], "strategyComments": [], "actionPlan": [], "finalRecommendation": local_analysis.get("recommendation") or "observe", "confidenceScore": None, "error": "LLM response did not contain a JSON object"}
        try:
            validated = StrategySpecRuntimeLlmEvaluationPayload.model_validate(
                result.json_payload
            )
        except ValueError:
            return {"status": "llm_parse_failed", "llmLogId": result.log_id, "summary": None, "strengths": [], "weaknesses": [], "riskWarnings": [], "strategyComments": [], "actionPlan": [], "finalRecommendation": local_analysis.get("recommendation") or "observe", "confidenceScore": None, "error": "LLM response did not match SpecRuntimeReportLlmEvaluationV1"}
        payload = validated.model_dump(by_alias=True)
        payload["llmLogId"] = result.log_id
        return payload

    async def _evaluate_saved_report_with_llm(
        self,
        *,
        period_type: str,
        report: dict[str, Any],
        request_id: str,
    ) -> tuple[str, str | None, dict[str, Any] | None, str | None]:
        if self._llm_service is None:
            return "llm_not_configured", None, None, "LLM service is not configured"
        module = (
            "strategy_spec_runtime_daily_report"
            if period_type == "daily"
            else "strategy_spec_runtime_periodic_report"
        )
        report_attachment = dict(report)
        report_attachment.pop("llmEvaluation", None)
        report_attachment.pop("llmError", None)
        report_attachment["llmStatus"] = "evaluation_requested"
        result = await self._llm_service.run(
            module=module,
            template_id=None,
            variables={
                "periodType": period_type,
                "files": [self._json_attachment("current_report.json", report_attachment)],
            },
            request_id=request_id,
        )
        if not result.ok:
            return "llm_request_failed", result.log_id, None, result.error or "LLM request failed"
        if not isinstance(result.json_payload, dict):
            return "llm_parse_failed", result.log_id, None, "LLM response did not contain a JSON object"
        return "evaluated", result.log_id, dict(result.json_payload), None

    @staticmethod
    def _delta(current: Any, previous: Any) -> float | None:
        if current is None or previous is None:
            return None
        try:
            return float(current) - float(previous)
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _finite_or_none(value: Any) -> float | None:
        if value is None:
            return None
        try:
            parsed = float(value)
        except (TypeError, ValueError):
            return None
        if parsed != parsed or parsed in {float("inf"), float("-inf")}:
            return None
        return parsed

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

    @staticmethod
    def _recommend(perf: dict[str, Any], *, drift_type: str, min_trades: int) -> str:
        if requires_immediate_pause(drift_type):
            return "pause"
        trade_count = int(perf.get("tradeCount") or 0)
        if trade_count < min_trades:
            return "observe"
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

    @staticmethod
    def _manual_llm_payload(payload: StrategySpecRuntimeManualLlmEvaluationRequest) -> dict[str, Any]:
        result = payload.model_dump(by_alias=True, mode="json")
        result["status"] = "manual_evaluated"
        result["source"] = "manual_entry"
        result["error"] = None
        return result

    @staticmethod
    def _orders_attachment(orders: Any, *, name: str) -> dict[str, Any] | None:
        if not isinstance(orders, list) or not orders:
            return None
        return {
            "name": name,
            "mime_type": "application/json",
            "content": json.dumps(orders, ensure_ascii=False, indent=2, default=str),
        }

    @classmethod
    def _performance_prompt_payload(cls, performance: dict[str, Any]) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        prompt_payload = dict(performance)
        files: list[dict[str, Any]] = []
        orders = prompt_payload.pop("recentOrders", None)
        attachment = cls._orders_attachment(orders, name="orders.json")
        if attachment is not None:
            files.append(attachment)
            prompt_payload["recentOrders"] = {
                "attachment": "orders.json",
                "count": len(orders) if isinstance(orders, list) else 0,
            }
        return prompt_payload, files

    @staticmethod
    def _json_attachment(name: str, payload: Any) -> dict[str, Any]:
        return {
            "name": name,
            "mime_type": "application/json",
            "content": json.dumps(payload, ensure_ascii=False, separators=(",", ":"), default=str),
        }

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
        files = [
            self._json_attachment(
                "current_report.json",
                {
                    "schemaVersion": "spec-runtime-evaluation-report-v1",
                    "periodType": payload.period_type,
                    "performance": performance,
                    "drift": drift,
                    "recommendation": recommendation,
                    "settings": settings.model_dump(by_alias=True),
                },
            )
        ]
        result = await self._llm_service.run(
            module=module,
            template_id=None,
            variables={
                "periodType": payload.period_type,
                "files": files,
            },
            request_id=str(payload.deployment_id or payload.package_id or "spec-runtime"),
        )
        if not result.ok:
            return "llm_request_failed", result.log_id, None, result.error or "LLM request failed"
        if not isinstance(result.json_payload, dict):
            return "llm_parse_failed", result.log_id, None, "LLM response did not contain a JSON object"
        return "evaluated", result.log_id, dict(result.json_payload), None
