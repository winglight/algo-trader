from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import Request

from src.optimizer_service.backtest import GridSearchBacktestEngine
from src.optimizer_service.plan_store import OptimizerPlan, OptimizerPlanStore
from src.optimizer_service.routes.optimize import list_parameter_groups
from src.optimizer_service.streaming_sink import BatchContext, CombinationStreamingSink


class StubPlanRepository:
    def __init__(self) -> None:
        self.plans: dict[str, OptimizerPlan] = {}

    async def list_plans(self) -> list[OptimizerPlan]:
        return list(self.plans.values())

    async def create(self, plan: OptimizerPlan) -> OptimizerPlan:
        self.plans[plan.id] = plan
        return plan

    async def update(self, plan: OptimizerPlan) -> OptimizerPlan:
        self.plans[plan.id] = plan
        return plan

    async def delete(self, plan_id: str) -> bool:
        return self.plans.pop(plan_id, None) is not None


def _build_report_payload(combinations: list[dict[str, Any]]) -> dict[str, Any]:
    sink = CombinationStreamingSink(chunk_size=1)
    total = len(combinations)
    for position, combo in enumerate(combinations):
        sink.emit(
            {
                "index": combo.get("index", 0),
                "feature": combo.get("feature"),
                "parameters": combo.get("parameters", {}),
                "metrics": combo.get("metrics", {}),
                "score": combo.get("metrics", {}).get("sharpe_ratio", 0.0),
            },
            batch=BatchContext(
                batch_id="report",
                chunk_index=position + 1,
                position=position,
                size=total,
            ),
        )
    combinations_uri = sink.finalize()
    return {
        "metrics": {
            "sharpe_ratio": max(combo["metrics"]["sharpe_ratio"] for combo in combinations),
            "max_drawdown": min(combo["metrics"]["max_drawdown"] for combo in combinations),
            "total_return": max(combo["metrics"]["total_return"] for combo in combinations),
            "combination_count": len(combinations),
            "combinations_uri": combinations_uri,
            "rankings": GridSearchBacktestEngine._build_rankings(combinations),
        },
        "samples": len(combinations),
        "completed_at": datetime.now(timezone.utc),
    }


@pytest.mark.anyio("asyncio")
async def test_parameter_groups_aggregate_horizon_metrics() -> None:
    repository = StubPlanRepository()
    store = OptimizerPlanStore(repository)
    await store.startup()

    plan = await store.create_plan(
        {
            "name": "Sample Plan",
            "strategy": "mean-reversion",
            "symbol": "ES",
            "parameters": {"base": {"alpha": [0.1, 0.2]}, "features": {}},
        }
    )

    report = await store.run_plan(plan.id)

    combinations = [
        {
            "index": 1,
            "feature": None,
            "parameters": {"alpha": 0.1},
            "metrics": {
                "sharpe_ratio": 1.25,
                "max_drawdown": -0.06,
                "total_return": 0.35,
                "horizon_statistics": {
                    "5m": {
                        "average_return": 0.018,
                        "total_return": 0.12,
                        "hit_rate": 0.58,
                        "sharpe_ratio": 1.15,
                        "max_drawdown": -0.04,
                    },
                    "1h": {
                        "average_return": 0.024,
                        "total_return": 0.20,
                        "hit_rate": 0.62,
                        "sharpe_ratio": 1.22,
                        "max_drawdown": -0.05,
                    },
                },
            },
        },
        {
            "index": 2,
            "feature": None,
            "parameters": {"alpha": 0.2},
            "metrics": {
                "sharpe_ratio": 1.10,
                "max_drawdown": -0.03,
                "total_return": 0.45,
                "horizon_statistics": {
                    "5m": {
                        "average_return": 0.022,
                        "total_return": 0.18,
                        "hit_rate": 0.6,
                        "sharpe_ratio": 1.32,
                        "max_drawdown": -0.035,
                    },
                    "1h": {
                        "average_return": 0.028,
                        "total_return": 0.26,
                        "hit_rate": 0.64,
                        "sharpe_ratio": 1.4,
                        "max_drawdown": -0.045,
                    },
                },
            },
        },
    ]

    result = _build_report_payload(combinations)
    await store.complete_task(report.task_id, state="completed", result=result)

    scope = {
        "type": "http",
        "app": SimpleNamespace(state=SimpleNamespace(optimizer_plan_store=store)),
        "headers": [],
    }
    request = Request(scope)

    response = await list_parameter_groups(request)

    assert set(response.groups.keys()) == {"1h", "5m"}

    five_minute_entries = response.groups["5m"]
    assert len(five_minute_entries) == 1
    entry = five_minute_entries[0]

    assert entry.plan_id == plan.id
    assert entry.plan_name == plan.name
    assert entry.symbol == plan.symbol
    assert entry.horizon == "5m"

    assert entry.top_by_sharpe is not None
    assert entry.top_by_sharpe.combination_index == 2
    assert entry.top_by_sharpe.sharpe == pytest.approx(1.32)
    assert entry.top_by_sharpe.horizon_total_return == pytest.approx(0.18)
    assert entry.top_by_sharpe.horizon_sharpe_ratio == pytest.approx(1.32)

    assert entry.top_by_return is not None
    assert entry.top_by_return.combination_index == 2
    assert entry.top_by_return.total_return == pytest.approx(0.18)
    assert entry.top_by_return.horizon_average_return == pytest.approx(0.022)
    assert entry.top_by_return.horizon_max_drawdown == pytest.approx(-0.035)

    assert entry.top_by_drawdown is not None
    assert entry.top_by_drawdown.combination_index == 2
    assert entry.top_by_drawdown.max_drawdown == pytest.approx(-0.035)
    assert entry.top_by_drawdown.horizon_sharpe_ratio == pytest.approx(1.32)

    assert entry.metrics.sharpe_ratio == pytest.approx(1.32)
    assert entry.metrics.total_return == pytest.approx(0.18)
    assert entry.metrics.max_drawdown == pytest.approx(-0.035)
    assert entry.rankings.sharpe_ratio == 1
    assert entry.rankings.total_return == 1
    assert entry.rankings.max_drawdown == 1

    payload = response.model_dump(by_alias=True)
    assert payload["groups"]["5m"][0]["topBySharpe"]["combinationIndex"] == 2
    assert payload["groups"]["5m"][0]["symbol"] == plan.symbol
    assert payload["groups"]["5m"][0]["metrics"]["totalReturn"] == pytest.approx(0.18)
    assert payload["groups"]["5m"][0]["rankings"]["maxDrawdown"] == 1
    assert payload["groups"]["5m"][0]["topByReturn"]["horizonMaxDrawdown"] == pytest.approx(-0.035)
    assert payload["groups"]["5m"][0]["topBySharpe"]["horizonSharpeRatio"] == pytest.approx(1.32)
