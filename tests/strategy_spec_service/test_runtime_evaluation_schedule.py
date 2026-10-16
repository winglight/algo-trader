from __future__ import annotations

import json
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from src.strategy_spec_service.runtime_evaluation_schemas import (
    StrategySpecRuntimeEvaluationSettings,
    StrategySpecRuntimeManualLlmEvaluationRequest,
    StrategySpecRuntimePeriodReportGenerateRequest,
    StrategySpecRuntimePeriodReportSummary,
    StrategySpecRuntimeReportGenerateRequest,
)
from src.strategy_spec_service.runtime_evaluation_scheduler import (
    StrategySpecRuntimeEvaluationScheduler,
)
from src.strategy_spec_service.runtime_evaluation_service import (
    REPORT_TIMEZONE,
    RUNTIME_PERIOD_DAILY_REPORT_LLM_MODULE,
    RUNTIME_PERIOD_PERIODIC_REPORT_LLM_MODULE,
    StrategySpecRuntimeEvaluationService,
)


def _utc(value: str) -> datetime:
    text = value.replace("Z", "+00:00")
    return datetime.fromisoformat(text).astimezone(UTC)


class _Repo:
    def __init__(self) -> None:
        self.claimed: set[tuple[str, str, datetime, datetime]] = set()
        self.task_runs: list[dict[str, Any]] = []

    async def load_settings(self) -> tuple[StrategySpecRuntimeEvaluationSettings, str | None]:
        return StrategySpecRuntimeEvaluationSettings(dailyReportTime="01:00", llmEnabled=True), None

    async def claim_scheduled_execution(
        self,
        *,
        trigger_type: str,
        period_type: str,
        period_start: datetime,
        period_end: datetime,
    ) -> bool:
        key = (trigger_type, period_type, period_start, period_end)
        if key in self.claimed:
            return False
        self.claimed.add(key)
        return True

    async def get_report_for_period(
        self,
        *,
        deployment_id: int,
        period_type: str,
        period_start: datetime,
        period_end: datetime,
    ) -> dict[str, Any] | None:
        return None

    async def save_task_run(self, payload: dict[str, Any]) -> dict[str, Any]:
        self.task_runs.append(payload)
        return payload


class _SpecService:
    async def list_deployments(self) -> Any:
        return SimpleNamespace(items=[SimpleNamespace(status="running", deployment_id=101)])

    async def get_version(self, version_id: int) -> Any:
        return SimpleNamespace(
            model_dump=lambda **_kwargs: {
                "id": version_id,
                "versionLabel": f"local-{version_id}",
                "remoteVersionLabel": f"studio-{version_id}",
            }
        )


class _CapturingLlm:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def run(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        return SimpleNamespace(
            ok=True,
            log_id="llm-log-period",
            json_payload={
                "summary": "Daily review",
                "finalRecommendation": "observe",
                "confidenceScore": 0.5,
            },
            error=None,
        )


class _TestService(StrategySpecRuntimeEvaluationService):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.generated_payloads: list[Any] = []

    async def generate_period_report(self, payload: Any) -> Any:
        self.generated_payloads.append(payload)
        return self._period_report_model(payload.period_type, payload.period_start, payload.period_end)

    @staticmethod
    def _period_report_model(period_type: str, period_start: str, period_end: str) -> Any:
        from src.strategy_spec_service.runtime_evaluation_schemas import StrategySpecRuntimePeriodReportSummary

        return StrategySpecRuntimePeriodReportSummary.model_validate(
            {
                "reportId": f"spec-report-{period_type}",
                "schemaVersion": "spec-runtime-report-v1",
                "periodType": period_type,
                "period": {"label": period_type, "start": period_start, "end": period_end},
                "periodLabel": period_type,
                "status": "completed",
                "dataStatus": "has_trades",
                "tradeCount": 1,
                "strategyCount": 1,
                "netPnl": 100.0,
                "finalRecommendation": "keep",
                "llmStatus": "not_requested",
                "llmLogId": None,
                "overall": {},
                "strategies": [],
                "comparison": {},
                "localAnalysis": {},
                "llmEvaluation": {},
                "appendix": {},
                "createdAt": period_end,
            }
        )


def test_period_report_summary_accepts_repository_execution_quality_projection() -> None:
    report = StrategySpecRuntimePeriodReportSummary.model_validate(
        {
            "reportId": "spec-report-daily",
            "schemaVersion": "spec-runtime-report-v1",
            "periodType": "daily",
            "period": {
                "label": "Daily",
                "start": "2026-06-01T04:00:00+00:00",
                "end": "2026-06-02T04:00:00+00:00",
            },
            "periodLabel": "Daily",
            "status": "completed",
            "dataStatus": "has_trades",
            "tradeCount": 1,
            "strategyCount": 1,
            "netPnl": 10.0,
            "finalRecommendation": "keep",
            "llmStatus": "not_requested",
            "llmLogId": None,
            "overall": {},
            "strategies": [],
            "comparison": {},
            "localAnalysis": {},
            "llmEvaluation": {},
            "appendix": {
                "executionQuality": {
                    "dailyReport": {"summary": {"exitOrderCount": 2}},
                },
            },
            "executionQuality": {
                "dailyReport": {"summary": {"exitOrderCount": 2}},
            },
            "createdAt": "2026-06-02T04:05:00+00:00",
        }
    )

    assert report.execution_quality["dailyReport"]["summary"]["exitOrderCount"] == 2


def test_daily_schedule_uses_previous_new_york_trading_day_and_utc_boundaries() -> None:
    settings = StrategySpecRuntimeEvaluationSettings(dailyReportTime="01:00")

    due = StrategySpecRuntimeEvaluationService.resolve_due_scheduled_periods(
        settings,
        now=_utc("2026-06-05T05:00:00Z"),
    )

    daily = [item for item in due if item[0] == "daily"]
    assert len(daily) >= 1
    _, start, end, metadata = daily[0]
    assert start == _utc("2026-06-04T04:00:00Z")
    assert end == _utc("2026-06-05T04:00:00Z")
    assert metadata["timezone"] == REPORT_TIMEZONE
    assert metadata["localDate"] == "2026-06-04"


def test_daily_schedule_catches_up_recent_trading_days_on_weekends() -> None:
    settings = StrategySpecRuntimeEvaluationSettings(dailyReportTime="01:00")

    saturday_due = StrategySpecRuntimeEvaluationService.resolve_due_scheduled_periods(
        settings,
        now=_utc("2026-06-07T05:00:00Z"),
    )

    daily = [item for item in saturday_due if item[0] == "daily"]
    assert daily
    assert daily[0][1] == _utc("2026-06-05T04:00:00Z")


def test_weekly_schedule_generates_previous_new_york_week_on_monday() -> None:
    settings = StrategySpecRuntimeEvaluationSettings(dailyReportTime="01:00", weeklyReportDay="MON")

    due = StrategySpecRuntimeEvaluationService.resolve_due_scheduled_periods(
        settings,
        now=_utc("2026-06-08T05:00:00Z"),
    )

    weekly = [item for item in due if item[0] == "weekly"]
    assert len(weekly) == 1
    _, start, end, metadata = weekly[0]
    assert start == _utc("2026-06-01T04:00:00Z")
    assert end == _utc("2026-06-08T04:00:00Z")
    assert metadata["localWeekStart"] == "2026-06-01"
    assert metadata["localWeekEnd"] == "2026-06-07"


def test_monthly_schedule_generates_previous_new_york_month_on_first_day() -> None:
    settings = StrategySpecRuntimeEvaluationSettings(dailyReportTime="01:00")

    due = StrategySpecRuntimeEvaluationService.resolve_due_scheduled_periods(
        settings,
        now=_utc("2026-07-01T05:00:00Z"),
    )

    monthly = [item for item in due if item[0] == "monthly"]
    assert len(monthly) == 1
    _, start, end, metadata = monthly[0]
    assert start == _utc("2026-06-01T04:00:00Z")
    assert end == _utc("2026-07-01T04:00:00Z")
    assert metadata["localMonth"] == "2026-06"


def test_weekly_period_report_label_uses_monday_to_friday_trading_dates() -> None:
    service = StrategySpecRuntimeEvaluationService(object(), spec_service=object())  # type: ignore[arg-type]

    _start, _end, period = service._resolve_period_range(  # noqa: SLF001
        "weekly",
        period_start="2026-06-15T04:00:00Z",
        period_end="2026-06-22T04:00:00Z",
    )

    assert period["label"] == "2026-06-15 - 2026-06-19"


def test_catalog_period_label_derives_weekly_trading_dates_from_utc_range() -> None:
    service = StrategySpecRuntimeEvaluationService(object(), spec_service=object())  # type: ignore[arg-type]

    label = service._catalog_period_label(  # noqa: SLF001
        "weekly",
        period={},
        period_start="2026-06-01T04:00:00+00:00",
        period_end="2026-06-08T04:00:00+00:00",
        fallback="2026-06-01 - 2026-06-08",
    )

    assert label == "2026-06-01 - 2026-06-05"


@pytest.mark.asyncio
async def test_scheduled_runner_does_not_log_when_no_period_is_due() -> None:
    repository = _Repo()
    service = _TestService(repository, spec_service=_SpecService())  # type: ignore[arg-type]

    reports = await service.run_scheduled_reports_with_log(now=_utc("2026-06-10T04:59:00Z"))

    assert reports == []
    assert repository.task_runs == []


@pytest.mark.asyncio
async def test_scheduled_runner_claims_each_due_period_only_once() -> None:
    repository = _Repo()
    service = _TestService(repository, spec_service=_SpecService())  # type: ignore[arg-type]
    now = _utc("2026-06-10T05:00:00Z")

    first = await service.run_scheduled_reports_with_log(now=now)
    second = await service.run_scheduled_reports_with_log(now=now)

    assert len(first) >= 1
    assert second == []
    assert service.generated_payloads
    assert all(payload.include_llm is False for payload in service.generated_payloads)
    assert len(repository.task_runs) == 1
    assert repository.task_runs[0]["generated_count"] == len(first)
    assert repository.task_runs[0]["details"]["reports"][0]["reportType"] == "period"
    assert repository.task_runs[0]["details"]["reports"][0]["reportPath"] == "/spec/runtime/reports/spec-report-daily"


def test_scheduler_waits_until_next_day_after_due_time() -> None:
    now = _utc("2026-06-10T05:00:00Z").astimezone(ZoneInfo(REPORT_TIMEZONE))
    sleep_seconds = StrategySpecRuntimeEvaluationScheduler._seconds_until_next_run(
        now=now,
        due_time=now.timetz().replace(tzinfo=None),
    )

    assert sleep_seconds == 24 * 60 * 60


def test_report_generation_llm_flags_default_to_false() -> None:
    assert StrategySpecRuntimeReportGenerateRequest().include_llm is False
    assert StrategySpecRuntimePeriodReportGenerateRequest().include_llm is False


def test_llm_performance_payload_moves_recent_orders_to_attachment() -> None:
    prompt_payload, files = StrategySpecRuntimeEvaluationService._performance_prompt_payload(
        {
            "netPnl": 12.5,
            "recentOrders": [
                {"orderId": 1, "symbol": "MNQ", "realizedPnl": 12.5},
                {"orderId": 2, "symbol": "MNQ", "realizedPnl": 0},
            ],
        }
    )

    assert prompt_payload == {
        "netPnl": 12.5,
        "recentOrders": {"attachment": "orders.json", "count": 2},
    }
    assert len(files) == 1
    assert files[0]["name"] == "orders.json"
    assert files[0]["mime_type"] == "application/json"
    assert "orderId" in files[0]["content"]


@pytest.mark.asyncio
async def test_single_strategy_report_llm_uses_current_report_attachment_only() -> None:
    llm = _CapturingLlm()
    service = StrategySpecRuntimeEvaluationService(_Repo(), spec_service=_SpecService(), llm_service=llm)  # type: ignore[arg-type]

    await service._evaluate_with_llm(  # noqa: SLF001
        payload=StrategySpecRuntimeReportGenerateRequest(deploymentId=101, periodType="daily"),
        performance={"netPnl": 12.5, "recentOrders": [{"orderId": 1, "packageVersionId": 42}]},
        drift={"driftType": "random_variation"},
        recommendation="observe",
        settings=StrategySpecRuntimeEvaluationSettings(),
    )

    variables = llm.calls[0]["variables"]
    assert set(variables) == {"periodType", "files"}
    assert [item["name"] for item in variables["files"]] == ["current_report.json"]
    attachment = json.loads(variables["files"][0]["content"])
    assert attachment["performance"]["recentOrders"][0]["packageVersionId"] == 42


@pytest.mark.asyncio
async def test_period_report_llm_uses_cross_strategy_period_template_module() -> None:
    llm = _CapturingLlm()
    service = StrategySpecRuntimeEvaluationService(_Repo(), spec_service=_SpecService(), llm_service=llm)  # type: ignore[arg-type]

    result = await service._evaluate_period_report_with_llm(  # noqa: SLF001
        period_type="daily",
        period={"label": "2026-06-15"},
        overall={"netPnl": 12.5, "tradeCount": 3},
        strategies=[{"deploymentId": 101, "netPnl": 12.5}],
        comparison={"previousNetPnl": 8.0},
        local_analysis={"recommendation": "observe"},
    )

    assert result["status"] == "evaluated"
    assert llm.calls[0]["module"] == RUNTIME_PERIOD_DAILY_REPORT_LLM_MODULE
    assert llm.calls[0]["module"] == "strategy_spec_runtime_daily_report"
    variables = llm.calls[0]["variables"]
    assert "overall" not in variables
    assert "strategies" not in variables
    assert variables["files"][0]["name"] == "current_report.json"
    attachment = json.loads(variables["files"][0]["content"])
    assert attachment["overall"]["netPnl"] == 12.5
    assert "performance" not in llm.calls[0]["variables"]


@pytest.mark.asyncio
async def test_period_report_llm_rejects_unrelated_json_object() -> None:
    class UnrelatedJsonLlm:
        async def run(self, **_kwargs: Any) -> Any:
            return SimpleNamespace(
                ok=True,
                log_id="llm-log-unrelated",
                json_payload={
                    "site_name": "Unrelated provider status",
                    "registration_enabled": True,
                },
                error=None,
            )

    service = StrategySpecRuntimeEvaluationService(
        _Repo(),
        spec_service=_SpecService(),
        llm_service=UnrelatedJsonLlm(),
    )  # type: ignore[arg-type]

    result = await service._evaluate_period_report_with_llm(  # noqa: SLF001
        period_type="daily",
        period={"label": "2026-06-15"},
        overall={"netPnl": 12.5, "tradeCount": 3},
        strategies=[],
        comparison={},
        local_analysis={"recommendation": "observe"},
    )

    assert result["status"] == "llm_parse_failed"
    assert result["llmLogId"] == "llm-log-unrelated"
    assert result["error"] == "LLM response did not match SpecRuntimeReportLlmEvaluationV1"


@pytest.mark.asyncio
async def test_report_strategy_versions_use_versions_recorded_on_orders() -> None:
    service = StrategySpecRuntimeEvaluationService(_Repo(), spec_service=_SpecService())  # type: ignore[arg-type]

    versions = await service._resolve_order_strategy_versions(  # noqa: SLF001
        [
            {"orderId": 1, "packageVersionId": 42},
            {"orderId": 2, "packageVersionId": 41},
            {"orderId": 3, "packageVersionId": 42},
        ]
    )

    assert versions == [
        {
            "versionId": 41,
            "versionLabel": "studio-41",
            "localVersionLabel": "local-41",
            "orderCount": 1,
        },
        {
            "versionId": 42,
            "versionLabel": "studio-42",
            "localVersionLabel": "local-42",
            "orderCount": 2,
        },
    ]


@pytest.mark.asyncio
async def test_existing_period_report_enriches_versions_from_period_order_evidence() -> None:
    class StoredReportRepo:
        async def get_period_report(self, report_id: str) -> dict[str, Any] | None:
            if report_id != "stored-report":
                return None
            return {
                "reportId": report_id,
                "schemaVersion": "spec-runtime-report-v1",
                "periodType": "daily",
                "period": {
                    "label": "2026-07-21",
                    "periodStart": "2026-07-21T04:00:00+00:00",
                    "periodEnd": "2026-07-22T04:00:00+00:00",
                },
                "periodLabel": "2026-07-21",
                "status": "completed",
                "dataStatus": "has_trades",
                "tradeCount": 1,
                "strategyCount": 1,
                "netPnl": 1.0,
                "finalRecommendation": "observe",
                "llmStatus": "not_requested",
                "llmLogId": None,
                "overall": {},
                "strategies": [{"deploymentId": 101, "strategyName": "TrendTracker"}],
                "comparison": {},
                "localAnalysis": {},
                "llmEvaluation": {},
                "appendix": {},
                "createdAt": "2026-07-22T05:00:00+00:00",
            }

    class StoredReportSpecService(_SpecService):
        async def get_deployment_performance(self, *_args: Any, **_kwargs: Any) -> Any:
            return SimpleNamespace(
                model_dump=lambda **_dump_kwargs: {
                    "deploymentId": 101,
                    "packageId": 7,
                    "packageKey": "trend-tracker",
                    "packageName": "TrendTracker",
                    "deploymentStatus": "running",
                    "tradeCount": 1,
                    "ordersTotal": 1,
                    "recentOrders": [{"orderId": 1, "symbol": "MNQ", "packageVersionId": 42}],
                }
            )

    service = StrategySpecRuntimeEvaluationService(StoredReportRepo(), spec_service=StoredReportSpecService())  # type: ignore[arg-type]

    report = await service.get_period_report("stored-report")

    assert report.strategies[0]["strategyVersions"] == [
        {
            "versionId": 42,
            "versionLabel": "studio-42",
            "localVersionLabel": "local-42",
            "orderCount": 1,
        }
    ]


@pytest.mark.asyncio
async def test_periodic_period_report_llm_uses_dedicated_periodic_module() -> None:
    llm = _CapturingLlm()
    service = StrategySpecRuntimeEvaluationService(_Repo(), spec_service=_SpecService(), llm_service=llm)  # type: ignore[arg-type]

    await service._evaluate_period_report_with_llm(  # noqa: SLF001
        period_type="weekly",
        period={"label": "2026-W24"},
        overall={"netPnl": 12.5, "tradeCount": 3},
        strategies=[{"deploymentId": 101, "netPnl": 12.5}],
        comparison={"previousNetPnl": 8.0},
        local_analysis={"recommendation": "observe"},
    )

    assert llm.calls[0]["module"] == RUNTIME_PERIOD_PERIODIC_REPORT_LLM_MODULE
    assert llm.calls[0]["module"] == "strategy_spec_runtime_periodic_report"


def test_manual_llm_payload_marks_manual_source() -> None:
    payload = StrategySpecRuntimeManualLlmEvaluationRequest(
        summary="Manual review",
        riskWarnings=["Drawdown increased"],
        manualActionSuggestions=["Check fills"],
        recommendation="observe",
        confidenceScore=0.7,
    )

    result = StrategySpecRuntimeEvaluationService._manual_llm_payload(payload)

    assert result["status"] == "manual_evaluated"
    assert result["source"] == "manual_entry"
    assert result["error"] is None
    assert result["summary"] == "Manual review"


def test_execution_quality_report_compares_protected_and_unprotected_slippage() -> None:
    strategies = [
        {
            "strategyName": "TrendTracker",
            "deploymentId": 8,
            "symbol": "MNQ",
            "strategyVersions": [{"versionId": 42, "versionLabel": "studio-v42"}],
            "orders": [
                {
                    "orderId": 7750,
                    "packageVersionId": 42,
                    "symbol": "MNQ",
                    "intentType": "exit",
                    "filledQuantity": 4,
                    "avgFillPrice": 30930.5,
                    "executedAt": "2026-06-15T14:31:00+00:00",
                    "metadata": {
                        "positionEffect": "CLOSE",
                        "eeRuleId": "hard_stop",
                        "orderSpecId": "order_spec.marketable_limit",
                        "notes": (
                            "Strategy EE requested EXIT_POSITION: current_stop_crossed. "
                            "LONG market price 30929.25 <= target threshold 30931.5; "
                            "breach 2.25 points; OrderRunner ExitProtection; "
                            "status=filled; fallbackUsed=false; timeframe[trigger=realtime monitor=1m]"
                        ),
                    },
                },
                {
                    "orderId": 7751,
                    "packageVersionId": 42,
                    "symbol": "MNQ",
                    "intentType": "exit",
                    "filledQuantity": 4,
                    "avgFillPrice": 30914.0,
                    "executedAt": "2026-06-16T14:31:00+00:00",
                    "metadata": {
                        "positionEffect": "CLOSE",
                        "eeRuleId": "hard_stop",
                        "orderSpecId": "order_spec.direct_limit",
                        "notes": (
                            "Strategy EE requested EXIT_POSITION: current_stop_crossed. "
                            "LONG market price 30929.25 <= target threshold 30931.5; "
                            "breach 2.25 points"
                        ),
                    },
                },
            ],
        }
    ]

    report = StrategySpecRuntimeEvaluationService._build_execution_quality_report(  # noqa: SLF001
        strategies,
        period={"label": "2026-06-15 - 2026-06-19"},
        period_type="weekly",
    )

    summary = report["weeklyTrendReport"]["summary"]
    assert summary["exitOrderCount"] == 2
    assert summary["protectedExitCount"] == 1
    assert summary["protectedAvgActualAdversePoints"] == 1.0
    assert summary["unprotectedAvgActualAdversePoints"] == 17.5
    assert summary["estimatedSavedPointsVsUnprotected"] == 16.5
    assert report["weeklyTrendReport"]["byTriggerTimeframe"][0]["key"] == "1m"
    assert report["dailyReport"]["byStrategy"][0]["key"] == "TrendTracker · studio-v42"


@pytest.mark.asyncio
async def test_scheduler_business_failure_waits_for_actual_settings_change():
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from src.strategy_spec_service.deployment_events import DeploymentChanges
    service = SimpleNamespace(settings_changes=DeploymentChanges(),
        get_settings=AsyncMock(side_effect=ValueError('invalid schedule')))
    scheduler = StrategySpecRuntimeEvaluationScheduler(service)
    scheduler.start()
    try:
        for _ in range(30): await asyncio.sleep(0)
        service.get_settings.assert_awaited_once()
        service.settings_changes.notify('unrelated', 'other')
        for _ in range(30): await asyncio.sleep(0)
        service.get_settings.assert_awaited_once()
        service.settings_changes.notify('strategy_spec.evaluation.settings', 'default')
        for _ in range(30): await asyncio.sleep(0)
        assert service.get_settings.await_count == 2
    finally:
        await scheduler.stop()


@pytest.mark.asyncio
async def test_scheduled_report_failure_does_not_read_settings_again_on_idle():
    import asyncio
    from datetime import time
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from src.strategy_spec_service.deployment_events import DeploymentChanges
    service = SimpleNamespace(settings_changes=DeploymentChanges(),
        get_settings=AsyncMock(return_value=(SimpleNamespace(daily_report_time='00:00'), None)),
        _parse_report_time=lambda _: time(0, 0),
        run_scheduled_reports_with_log=AsyncMock(side_effect=ValueError('report refused')))
    scheduler = StrategySpecRuntimeEvaluationScheduler(service)
    scheduler.start()
    try:
        for _ in range(30): await asyncio.sleep(0)
        service.get_settings.assert_awaited_once()
        service.run_scheduled_reports_with_log.assert_awaited_once()
    finally:
        await scheduler.stop()
