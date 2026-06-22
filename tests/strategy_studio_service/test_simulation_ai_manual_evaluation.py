from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any

import pytest

from src.strategy_studio_service.simulation_evaluation_schemas import (
    StudioSimulationAiEvaluationGenerateRequest,
    StudioSimulationAiEvaluationManualRequest,
)
from src.strategy_studio_service.simulation_evaluation_service import StudioSimulationAiEvaluationService


class _Repository:
    def __init__(self) -> None:
        self.saved: dict[str, Any] | None = None
        self.items: list[dict[str, Any]] = []

    async def save_evaluation(self, **kwargs: Any) -> dict[str, Any]:
        self.saved = kwargs
        self.items.append(kwargs)
        evaluation = dict(kwargs["evaluation"]) if kwargs["evaluation"] is not None else None
        payload = {
            "runId": kwargs["run_id"],
            "status": kwargs["status"],
            "templateId": kwargs["template_id"],
            "evaluation": evaluation,
            "error": kwargs.get("error_message"),
        }
        if evaluation is not None:
            payload.update(evaluation)
        return payload

    async def latest_for_run(self, run_id: str) -> dict[str, Any] | None:
        for item in reversed(self.items):
            if item["run_id"] != run_id:
                continue
            evaluation = dict(item["evaluation"]) if item["evaluation"] is not None else None
            payload = {
                "runId": item["run_id"],
                "status": item["status"],
                "templateId": item["template_id"],
                "evaluation": evaluation,
                "error": item.get("error_message"),
            }
            if evaluation is not None:
                payload.update(evaluation)
            return payload
        return None


class _EventRepository:
    async def get_signal_events(self, *_: Any, **__: Any) -> list[dict[str, Any]]:
        return []

    async def get_risk_events(self, *_: Any, **__: Any) -> list[dict[str, Any]]:
        return [
            {
                "payload": {
                    "reasons": ["1d trend unavailable.", "max risk per trade passed"],
                    "ruleResults": [
                        {"ruleId": "workflow.preEntryRisk", "decision": "block"},
                        {"ruleId": "max_risk_per_trade.default", "decision": "allow"},
                    ],
                }
            }
        ]

    async def get_exit_events(self, *_: Any, **__: Any) -> list[dict[str, Any]]:
        return [
            {
                "payload": {
                    "experimentId": "baseline",
                    "decision": {
                        "action": {"type": "NO_ACTION", "reason": "no_rule_triggered"},
                        "source": {"ruleId": None},
                        "explanation": {
                            "unrealizedPnLPoints": 4.5,
                            "mfePoints": 5.0,
                            "maePoints": -1.0,
                            "currentRR": 0.4,
                            "holdingBars": 3,
                            "holdingSeconds": 900,
                        },
                    },
                }
            }
        ]

    async def get_order_events(self, *_: Any, **__: Any) -> list[dict[str, Any]]:
        return [
            {
                "payload": {
                    "experimentId": "baseline",
                    "status": "simulated",
                    "assetSimulation": {
                        "summary": {
                            "ev_pnl": -1.0,
                            "p_loss": 0.11,
                            "fill_prob_30s": 0.95,
                            "expected_slippage": 1.0,
                            "var_95": -7.0,
                            "es_95": -9.0,
                        }
                    },
                }
            }
        ]


class _Runner:
    repository = _EventRepository()
    notify_count = 0

    async def get_run(self, run_id: str) -> SimpleNamespace:
        return SimpleNamespace(run_id=run_id, status="completed")

    async def notify_run_updated(self, run_id: str) -> None:
        assert run_id == "run-1"
        self.notify_count += 1

    async def get_report(self, run_id: str) -> SimpleNamespace:
        return SimpleNamespace(
            workflow={"workflowId": "wf-1"},
            window={"startTime": "2026-01-01T00:00:00Z", "endTime": "2026-01-31T00:00:00Z"},
            template={"templateId": "deployment_readiness"},
            verdict="watch",
            confidence_score=0.56,
            stage_summaries=[],
            signal_diagnostics={
                "metrics": {
                    "trendFlipRate": 1.0,
                    "sameDirectionRepeatRate": 0.0,
                    "avgSignalsPerDay": 7.5,
                    "targetSignalsPerDay": 2.8,
                },
                "candidateComparisons": [{"experimentId": "candidate-1", "comparable": True}],
            },
            risk_diagnostics={},
            exit_diagnostics={},
            order_diagnostics={},
            tradeDiagnostics={
                "baseline": {
                    "status": "completed",
                    "source": "simulation_trade_ledger",
                    "pricingModel": "bar_close_exit_ledger",
                    "closedTrades": 3,
                    "totalPnl": 42.5,
                    "winRate": 0.666667,
                    "profitFactor": 2.5,
                    "maxDrawdown": 8.0,
                    "exitReasonCounts": {"end_of_window": 1, "opposite_signal": 2},
                }
            },
            recommendations=[],
            generated_at=SimpleNamespace(isoformat=lambda: "2026-06-13T00:00:00+00:00"),
        )


class _LlmService:
    def __init__(self) -> None:
        self.variables: dict[str, Any] | None = None

    async def run(self, **kwargs: Any) -> SimpleNamespace:
        self.variables = kwargs["variables"]
        return SimpleNamespace(
            ok=True,
            log_id="llm-log-1",
            json_payload={"summary": "Reviewed", "recommendation": "watch", "confidenceScore": 0.5},
            error=None,
        )


class _SlowLlmService:
    async def run(self, **_: Any) -> SimpleNamespace:
        await asyncio.sleep(10)
        return SimpleNamespace(
            ok=True,
            log_id="llm-log-slow",
            json_payload={"summary": "Reviewed", "recommendation": "watch"},
            error=None,
        )


class _MonteCarloRepository:
    async def latest_report_for_source(self, source_type: str, source_run_id: str) -> dict[str, Any] | None:
        assert source_type == "studio_simulation"
        assert source_run_id == "run-1"
        return {
            "analysisId": "mc-1",
            "verdict": "ready",
            "reliabilityScore": 0.72,
            "sampleQuality": {"status": "usable", "orderEventCount": 4124},
            "reliability": {
                "executionReadinessScore": 0.72,
                "baseline": {"orderEvents": 4124, "avgFillProbability": 0.95},
                "worstScenario": {"fillProbability": 0.8725, "expectedSlippage": 5.25},
            },
            "recommendations": [
                {
                    "type": "risk_config",
                    "severity": "medium",
                    "title": "Promote simulation-derived daily stop candidates",
                    "details": {"sampleEventIds": ["risk_1", "risk_2"]},
                }
            ],
        }

    async def latest_for_source(self, *_: Any, **__: Any) -> None:
        return None


@pytest.mark.asyncio
async def test_manual_simulation_ai_evaluation_is_structured_and_saved() -> None:
    repository = _Repository()
    service = StudioSimulationAiEvaluationService(repository, runner=_Runner())  # type: ignore[arg-type]

    result = await service.save_manual(
        "run-1",
        StudioSimulationAiEvaluationManualRequest.model_validate(
            {
                "evaluation": {
                    "summary": "Human review",
                    "recommendation": "run_targeted_trend_sweep",
                    "confidenceScore": 0.72,
                    "strengths": ["Replay completed"],
                    "weaknesses": ["Candidate sample is degenerate"],
                    "riskWarnings": ["Risk coverage should be reviewed"],
                    "nextActions": ["Add trend-label validation candidates"],
                }
            }
        ),
    )

    assert result["status"] == "manual_evaluated"
    assert result["evaluation"]["source"] == "manual"
    assert result["evaluation"]["runId"] == "run-1"
    assert result["confidenceScore"] == 0.72
    assert repository.saved is not None
    assert repository.saved["llm_log_id"] is None


@pytest.mark.asyncio
async def test_manual_simulation_ai_evaluation_requires_recommendation() -> None:
    service = StudioSimulationAiEvaluationService(_Repository(), runner=_Runner())  # type: ignore[arg-type]

    with pytest.raises(ValueError, match="recommendation"):
        await service.save_manual(
            "run-1",
            StudioSimulationAiEvaluationManualRequest.model_validate({"evaluation": {"summary": "Missing action"}}),
        )


@pytest.mark.asyncio
async def test_generate_simulation_ai_evaluation_sends_analysis_as_attachment() -> None:
    repository = _Repository()
    llm_service = _LlmService()
    service = StudioSimulationAiEvaluationService(
        repository,
        runner=_Runner(),
        llm_service=llm_service,
        monte_carlo_repository=_MonteCarloRepository(),  # type: ignore[arg-type]
    )  # type: ignore[arg-type]

    result = await service.generate_now(
        "run-1",
        StudioSimulationAiEvaluationGenerateRequest.model_validate({"includeEvents": 40}),
    )

    assert result["status"] == "evaluated"
    assert llm_service.variables is not None
    assert "review_brief" not in llm_service.variables
    assert "attachment_context_hint" not in llm_service.variables
    assert "simulation" not in llm_service.variables
    files = llm_service.variables["files"]
    assert files[0]["name"] == "simulation_analysis.json"
    attached = json.loads(files[0]["content"])
    assert attached["llmInputMode"] == "brief_prompt_with_json_attachment"
    assert attached["monteCarloStress"]["analysisId"] == "mc-1"
    assert attached["monteCarloStress"]["verdict"] == "ready"
    assert attached["monteCarloStress"]["reliability"]["worstScenario"]["expectedSlippage"] == 5.25
    assert attached["candidateDesignRequest"]["needed"] is True
    assert "single-parameter HMA length sweeps" in attached["candidateDesignRequest"]["avoid"]
    assert "sampleEventIds" not in json.dumps(attached["monteCarloStress"])
    assert "eventSamples" not in attached
    assert attached["localAnalysis"]["topRiskBlockReasons"][0]["reason"] == "1d trend unavailable."
    performance = attached["localAnalysis"]["tradeAndExitPerformance"]
    assert performance["availability"]["closedTradePnl"] is True
    assert performance["closedTradePerformance"]["source"] == "simulation_trade_ledger"
    assert performance["closedTradePerformance"]["closedTrades"] == 3
    assert performance["closedTradePerformance"]["totalPnl"] == 42.5
    assert performance["availability"]["exitStateSnapshots"] is True
    assert "expectedPnl" not in performance["orderExecutionByExperiment"][0]
    assert "var95" not in performance["orderExecutionByExperiment"][0]
    assert "es95" not in performance["orderExecutionByExperiment"][0]
    assert "unrealizedPnlPoints" not in performance["exitEngineByExperiment"][0]
    assert "mfePoints" not in performance["exitEngineByExperiment"][0]
    assert "maePoints" not in performance["exitEngineByExperiment"][0]
    assert performance["exitEngineByRule"][0]["topReasons"][0]["reason"] == "no_rule_triggered"
    assert repository.saved is not None
    assert "eventSamples" not in repository.saved["input_summary"]


@pytest.mark.asyncio
async def test_generate_simulation_ai_evaluation_queues_without_waiting_for_llm() -> None:
    repository = _Repository()
    llm_service = _SlowLlmService()
    service = StudioSimulationAiEvaluationService(
        repository,
        runner=_Runner(),
        llm_service=llm_service,  # type: ignore[arg-type]
        llm_timeout_seconds=1.0,
    )  # type: ignore[arg-type]

    result = await service.generate(
        "run-1",
        StudioSimulationAiEvaluationGenerateRequest.model_validate({"includeEvents": 0}),
    )

    assert result["status"] == "queued"
    assert repository.saved is not None
    assert repository.saved["status"] == "queued"
    await service.aclose()


@pytest.mark.asyncio
async def test_generate_simulation_ai_evaluation_background_task_records_timeout() -> None:
    repository = _Repository()
    service = StudioSimulationAiEvaluationService(
        repository,
        runner=_Runner(),
        llm_service=_SlowLlmService(),  # type: ignore[arg-type]
        llm_timeout_seconds=0.01,
    )  # type: ignore[arg-type]

    result = await service.generate_now(
        "run-1",
        StudioSimulationAiEvaluationGenerateRequest.model_validate({"includeEvents": 0}),
    )

    assert result["status"] == "llm_request_failed"
    assert "timed out" in result["error"]
    assert repository.saved is not None
    assert repository.saved["llm_log_id"] is None
    assert repository.saved["evaluation"] is None
