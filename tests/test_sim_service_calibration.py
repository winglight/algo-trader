from __future__ import annotations

from typing import Any, Mapping

import pytest

from src.sim_service.schemas import SimEstimateRequest, SimEstimateResponse
from src.sim_service.service import SimulationService


class _FakeSimulationRepository:
    def __init__(self, profile: dict[str, Any]) -> None:
        self.profile = profile
        self.profile_requests: list[Mapping[str, Any]] = []
        self.persisted_results: list[SimEstimateResponse] = []

    async def build_execution_calibration_profile(
        self,
        *,
        trade_candidate: Mapping[str, Any],
        min_samples: int = 20,
        limit: int = 500,
    ) -> dict[str, Any]:
        self.profile_requests.append(
            {
                "trade_candidate": dict(trade_candidate),
                "min_samples": min_samples,
                "limit": limit,
            }
        )
        return dict(self.profile)

    async def create_completed_run(
        self,
        *,
        request: SimEstimateRequest,
        result: SimEstimateResponse,
        priority: int = 0,
    ) -> None:
        self.persisted_results.append(result)


@pytest.mark.asyncio
async def test_sim_service_uses_repository_calibration_profile_when_payoff_has_no_profile() -> None:
    repository = _FakeSimulationRepository(
        {
            "calibrated": True,
            "source": "orders.order_fills",
            "sampleCount": 25,
            "minSamples": 20,
            "avgAbsSlippage": 0.5,
            "fillProbability": 0.8,
            "lossProbability": 0.3,
        }
    )
    service = SimulationService(repository=repository)  # type: ignore[arg-type]

    result = await service.estimate(
        SimEstimateRequest(
            correlation_id="test",
            trade_candidate={"symbol": "MNQ", "strategy_id": "wf-test", "quantity": 1, "entry_price": 100, "mark_price": 100},
            payoff_spec={"horizon_s": 30, "calibrationMinSamples": 20},
        )
    )

    assert repository.profile_requests[0]["trade_candidate"]["symbol"] == "MNQ"
    assert result.summary["expected_slippage"] == 0.5
    assert result.summary["fill_prob_30s"] == 0.8
    assert result.summary["p_loss"] == 0.3
    assert result.diagnostics["calibrated"] is True
    assert repository.persisted_results[0].sim_run_id == result.sim_run_id


@pytest.mark.asyncio
async def test_sim_service_reuses_calibration_profile_for_same_execution_key() -> None:
    repository = _FakeSimulationRepository(
        {
            "calibrated": True,
            "source": "orders.order_fills",
            "sampleCount": 25,
            "minSamples": 20,
            "avgAbsSlippage": 0.5,
            "fillProbability": 0.8,
            "lossProbability": 0.3,
        }
    )
    service = SimulationService(repository=repository)  # type: ignore[arg-type]
    request = SimEstimateRequest(
        correlation_id="test",
        trade_candidate={
            "symbol": "MNQ",
            "strategy_id": "wf-test",
            "order_type": "MKT",
            "quantity": 1,
            "entry_price": 100,
            "mark_price": 100,
        },
        payoff_spec={"horizon_s": 30, "calibrationMinSamples": 20},
    )

    first = await service.estimate(request)
    second = await service.estimate(request)

    assert len(repository.profile_requests) == 1
    assert first.summary["expected_slippage"] == second.summary["expected_slippage"] == 0.5
    assert len(repository.persisted_results) == 2


@pytest.mark.asyncio
async def test_sim_service_does_not_fetch_repository_profile_when_payoff_profile_is_explicit() -> None:
    repository = _FakeSimulationRepository({"calibrated": False, "sampleCount": 0, "minSamples": 20})
    service = SimulationService(repository=repository)  # type: ignore[arg-type]

    result = await service.estimate(
        SimEstimateRequest(
            correlation_id="test",
            trade_candidate={"symbol": "MNQ", "quantity": 1, "entry_price": 100, "mark_price": 100},
            payoff_spec={
                "horizon_s": 30,
                "calibrationProfile": {
                    "calibrated": True,
                    "source": "manual",
                    "sampleCount": 20,
                    "minSamples": 20,
                    "avgAbsSlippage": 0.25,
                    "fillProbability": 0.9,
                    "lossProbability": 0.2,
                },
            },
        )
    )

    assert repository.profile_requests == []
    assert result.summary["expected_slippage"] == 0.25
    assert result.summary["fill_prob_30s"] == 0.9
    assert result.summary["p_loss"] == 0.2
