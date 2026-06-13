from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from src.strategy.runtime_simulation_repository import StrategyRuntimeSimulationRepository


class _FakeRepository(StrategyRuntimeSimulationRepository):
    def __init__(self) -> None:
        self.executed: list[tuple[str, tuple[Any, ...]]] = []

    async def execute(self, sql: str, parameters: tuple[Any, ...] | None = None, *, commit: bool = True) -> Any:  # type: ignore[override]
        self.executed.append((sql, tuple(parameters or ())))
        return None

    async def fetch_all(self, sql: str, parameters: tuple[Any, ...] | None = None) -> list[dict[str, Any]]:  # type: ignore[override]
        return [
            {
                "trace_id": "srsim_1",
                "sim_run_id": "srsim_1",
                "exec_plan_id": "srsim_1:exec_plan",
                "decision_trace_id": "dt_1",
                "workflow_id": "wf_1",
                "spec_hash": "hash_1",
                "strategy_id": "strategy_1",
                "strategy_name": "Strategy One",
                "symbol": "MNQ",
                "side": "BUY",
                "quantity": 1.0,
                "order_type": "LIMIT",
                "order_status": "blocked",
                "status": "blocked",
                "action": "block",
                "reason": "strategy_simulation_threshold_breach",
                "enforcement_mode": "block",
                "summary_json": '{"p_loss":0.4}',
                "recommendations_json": '{"suggested_exec_plan":{"order_type":"MARKET"}}',
                "breaches_json": '[{"metric":"p_loss"}]',
                "logs_json": '[{"level":"WARN"}]',
                "trace_json": '{"kind":"strategy_runtime_simulation"}',
                "created_at": datetime(2026, 1, 1, tzinfo=UTC),
                "evaluated_at": datetime(2026, 1, 1, tzinfo=UTC),
            }
        ]


@pytest.mark.asyncio
async def test_record_decision_persists_runtime_simulation_trace() -> None:
    repository = _FakeRepository()

    await repository.record_decision(
        strategy_id="strategy_1",
        strategy_name="Strategy One",
        order={"symbol": "MNQ", "side": "BUY", "quantity": 1, "order_type": "MARKET"},
        order_status="blocked",
        decision={
            "status": "blocked",
            "action": "block",
            "reason": "strategy_simulation_threshold_breach",
            "enforcement_mode": "block",
            "trace": {
                "traceId": "srsim_1",
                "kind": "strategy_runtime_simulation",
                "evaluatedAt": "2026-01-01T00:00:00+00:00",
                "estimate": {"summary": {"p_loss": 0.4}, "recommendations": {}},
                "breaches": [{"metric": "p_loss"}],
            },
        },
    )

    assert len(repository.executed) == 1
    assert "strategy_runtime_simulation_runs" in repository.executed[0][0]
    assert repository.executed[0][1][0] == "srsim_1"
    assert repository.executed[0][1][12] == "blocked"


@pytest.mark.asyncio
async def test_list_runs_maps_runtime_simulation_rows() -> None:
    repository = _FakeRepository()

    payload = await repository.list_runs(limit=10, symbol="MNQ")

    assert payload["scope"] == "strategy_runtime"
    assert payload["source"] == "strategy_runtime_simulation_runs"
    assert payload["items"][0]["status"] == "blocked"
    assert payload["items"][0]["summary"]["p_loss"] == 0.4
    assert payload["items"][0]["breaches"][0]["metric"] == "p_loss"
