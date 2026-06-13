from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from src.strategy_studio_service.simulation_evaluation_schemas import StudioSimulationAiEvaluationManualRequest
from src.strategy_studio_service.simulation_evaluation_service import StudioSimulationAiEvaluationService


class _Repository:
    def __init__(self) -> None:
        self.saved: dict[str, Any] | None = None

    async def save_evaluation(self, **kwargs: Any) -> dict[str, Any]:
        self.saved = kwargs
        evaluation = dict(kwargs["evaluation"])
        return {
            "runId": kwargs["run_id"],
            "status": kwargs["status"],
            "templateId": kwargs["template_id"],
            "evaluation": evaluation,
            **evaluation,
        }


class _EventRepository:
    async def get_signal_events(self, *_: Any, **__: Any) -> list[dict[str, Any]]:
        return []

    async def get_risk_events(self, *_: Any, **__: Any) -> list[dict[str, Any]]:
        return []

    async def get_exit_events(self, *_: Any, **__: Any) -> list[dict[str, Any]]:
        return []

    async def get_order_events(self, *_: Any, **__: Any) -> list[dict[str, Any]]:
        return []


class _Runner:
    repository = _EventRepository()

    async def get_run(self, run_id: str) -> SimpleNamespace:
        return SimpleNamespace(run_id=run_id, status="completed")

    async def get_report(self, run_id: str) -> SimpleNamespace:
        return SimpleNamespace(
            workflow={"workflowId": "wf-1"},
            window={"startTime": "2026-01-01T00:00:00Z", "endTime": "2026-01-31T00:00:00Z"},
            template={"templateId": "deployment_readiness"},
            verdict="watch",
            confidence_score=0.56,
            stage_summaries=[],
            signal_diagnostics={},
            risk_diagnostics={},
            exit_diagnostics={},
            order_diagnostics={},
            recommendations=[],
            generated_at=SimpleNamespace(isoformat=lambda: "2026-06-13T00:00:00+00:00"),
        )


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
