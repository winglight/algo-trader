from __future__ import annotations

import asyncio
from copy import deepcopy
from types import SimpleNamespace
from typing import Any

import pytest

from src.strategy_spec_service.runtime_evaluation_service import (
    StrategySpecRuntimeEvaluationService,
)


def _report() -> dict[str, Any]:
    return {
        "reportId": "spec_report_async",
        "schemaVersion": "spec-runtime-report-v1",
        "periodType": "daily",
        "period": {
            "label": "2026-07-23",
            "periodStart": "2026-07-23T00:00:00+00:00",
            "periodEnd": "2026-07-24T00:00:00+00:00",
        },
        "periodLabel": "2026-07-23",
        "status": "completed",
        "dataStatus": "has_trades",
        "tradeCount": 2,
        "strategyCount": 0,
        "netPnl": 10.0,
        "finalRecommendation": "observe",
        "llmStatus": "not_requested",
        "llmLogId": None,
        "overall": {"tradeCount": 2, "netPnl": 10.0},
        "strategies": [],
        "comparison": {},
        "localAnalysis": {"recommendation": "observe"},
        "llmEvaluation": {"status": "not_requested"},
        "appendix": {},
        "executionQuality": {},
        "createdAt": "2026-07-24T00:01:00+00:00",
    }


class _Repository:
    def __init__(self, *, status: str = "not_requested") -> None:
        self.summary = _report()
        self.summary["llmStatus"] = status
        self.payload = deepcopy(self.summary)

    async def get_period_report(self, report_id: str) -> dict[str, Any] | None:
        return deepcopy(self.summary) if report_id == self.summary["reportId"] else None

    async def get_period_report_payload(self, report_id: str) -> dict[str, Any] | None:
        return deepcopy(self.payload) if report_id == self.summary["reportId"] else None

    async def queue_period_report_llm_evaluation(
        self,
        *,
        report_id: str,
        report: dict[str, Any],
    ) -> tuple[dict[str, Any] | None, bool]:
        if report_id != self.summary["reportId"]:
            return None, False
        if self.summary["llmStatus"] in {"evaluation_queued", "evaluation_running"}:
            return deepcopy(self.summary), False
        self.summary["llmStatus"] = "evaluation_queued"
        self.summary["llmLogId"] = None
        self.payload = deepcopy(report)
        return deepcopy(self.summary), True

    async def update_period_report_manual_llm_evaluation(
        self,
        *,
        report_id: str,
        final_recommendation: str,
        llm_status: str,
        llm_log_id: str | None,
        report: dict[str, Any],
    ) -> dict[str, Any] | None:
        if report_id != self.summary["reportId"]:
            return None
        self.summary["finalRecommendation"] = final_recommendation
        self.summary["llmStatus"] = llm_status
        self.summary["llmLogId"] = llm_log_id
        self.summary["llmEvaluation"] = deepcopy(report.get("llmEvaluation") or {})
        self.payload = deepcopy(report)
        return deepcopy(self.summary)

    async def list_pending_period_report_llm_evaluations(self) -> list[str]:
        if self.summary["llmStatus"] in {"evaluation_queued", "evaluation_running"}:
            return [str(self.summary["reportId"])]
        return []

    async def list_pending_report_llm_evaluations(self) -> list[str]:
        return []


class _BlockingLlm:
    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.call_count = 0

    async def run(self, **_kwargs: Any) -> Any:
        self.call_count += 1
        self.started.set()
        await self.release.wait()
        return SimpleNamespace(
            ok=True,
            log_id="llm-log-async",
            json_payload={
                "summary": "Completed outside the HTTP request.",
                "strengths": [],
                "weaknesses": [],
                "riskWarnings": [],
                "strategyComments": [],
                "actionPlan": ["Keep observing."],
                "finalRecommendation": "observe",
                "confidenceScore": 0.8,
            },
            error=None,
        )


@pytest.mark.asyncio
async def test_period_llm_request_returns_queued_and_deduplicates_background_work() -> None:
    repository = _Repository()
    llm = _BlockingLlm()
    service = StrategySpecRuntimeEvaluationService(
        repository,  # type: ignore[arg-type]
        spec_service=SimpleNamespace(),  # type: ignore[arg-type]
        llm_service=llm,
    )

    queued = await service.request_period_report_llm_evaluation("spec_report_async")

    assert queued.llm_status == "evaluation_queued"
    await asyncio.wait_for(llm.started.wait(), timeout=1)

    duplicate = await service.request_period_report_llm_evaluation("spec_report_async")

    assert duplicate.llm_status == "evaluation_running"
    assert llm.call_count == 1

    llm.release.set()
    await asyncio.gather(*service._period_llm_tasks.values())  # noqa: SLF001

    completed = await repository.get_period_report("spec_report_async")
    assert completed is not None
    assert completed["llmStatus"] == "evaluated"
    assert completed["llmLogId"] == "llm-log-async"
    await service.shutdown()


@pytest.mark.asyncio
async def test_pending_period_llm_work_is_resumed_after_service_start() -> None:
    repository = _Repository(status="evaluation_running")
    llm = _BlockingLlm()
    service = StrategySpecRuntimeEvaluationService(
        repository,  # type: ignore[arg-type]
        spec_service=SimpleNamespace(),  # type: ignore[arg-type]
        llm_service=llm,
    )

    await service.resume_pending_llm_evaluations()
    await asyncio.wait_for(llm.started.wait(), timeout=1)

    assert llm.call_count == 1
    llm.release.set()
    await asyncio.gather(*service._period_llm_tasks.values())  # noqa: SLF001
    assert repository.summary["llmStatus"] == "evaluated"
    await service.shutdown()


@pytest.mark.asyncio
async def test_completed_period_evaluation_notifies_report_subscribers():
    repository = _Repository()
    updates = []
    async def notify(report_id, report_type):
        updates.append((report_id, report_type))
    service = StrategySpecRuntimeEvaluationService(repository, spec_service=SimpleNamespace(), on_report_updated=notify)
    async def evaluate(report_id):
        return repository.payload
    service.evaluate_period_report_with_llm = evaluate
    await service._run_period_llm_evaluation(repository.summary["reportId"])
    assert updates == [(repository.summary["reportId"], "period")]
