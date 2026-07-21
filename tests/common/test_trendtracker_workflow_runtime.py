from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from ati_shared_sdk.common.workflow_runtime.schemas import (
    StrategyStudioWorkflowDefinition,
    StrategyStudioWorkflowEdge,
    StrategyStudioWorkflowExecutionProfile,
    StrategyStudioWorkflowNode,
)
from ati_shared_sdk.common.workflow_runtime.workflow_engine import (
    StrategyStudioWorkflowEngine,
)


def _trend_bars(count: int = 120) -> list[dict[str, object]]:
    start = datetime(2026, 7, 20, tzinfo=timezone.utc)
    return [
        {
            "timestamp": (start + timedelta(minutes=5 * index)).isoformat(),
            "open": 20_000 + index,
            "high": 20_002 + index,
            "low": 19_998 + index,
            "close": 20_001 + index,
            "volume": 1_000 + index,
        }
        for index in range(count)
    ]


def test_trendtracker_output_contract_can_feed_trend_guardrails() -> None:
    workflow = StrategyStudioWorkflowDefinition(
        workflowId="wf-trendtracker-contract",
        name="TrendTracker contract",
        executionProfile=StrategyStudioWorkflowExecutionProfile(symbol="MNQ", timeframe="5m"),
        nodes=[
            StrategyStudioWorkflowNode(
                nodeId="bars",
                type="source.market_bars",
                title="Bars",
                config={"symbol": "MNQ", "timeframe": "5m", "lookbackBars": 720},
            ),
            StrategyStudioWorkflowNode(
                nodeId="trend",
                type="strategy.trend_tracker",
                title="TrendTracker",
                config={"hmaLen": 55, "rsiLen": 14, "autoLen": 600},
            ),
            StrategyStudioWorkflowNode(
                nodeId="features",
                type="feature.indicator_pack",
                title="Features",
                config={},
            ),
            StrategyStudioWorkflowNode(
                nodeId="guardrails",
                type="risk.trend_guardrails",
                title="Guardrails",
                config={},
            ),
        ],
        edges=[
            StrategyStudioWorkflowEdge(
                fromNodeId="bars",
                toNodeId="trend",
                toInputKey="bars",
                fromPath="$.data.bars",
            ),
            StrategyStudioWorkflowEdge(
                fromNodeId="trend",
                toNodeId="guardrails",
                toInputKey="decision",
                fromPath="$",
            ),
            StrategyStudioWorkflowEdge(
                fromNodeId="bars",
                toNodeId="features",
                toInputKey="bars",
                fromPath="$.data.bars",
            ),
            StrategyStudioWorkflowEdge(
                fromNodeId="features",
                toNodeId="guardrails",
                toInputKey="features",
                fromPath="$",
            ),
        ],
        outputNodeId="guardrails",
    )

    issues = StrategyStudioWorkflowEngine().validate(workflow)

    assert not [issue for issue in issues if issue.severity == "error"]


@pytest.mark.asyncio
async def test_trendtracker_runtime_emits_decision_result_envelope() -> None:
    engine = StrategyStudioWorkflowEngine()
    node = StrategyStudioWorkflowNode(
        nodeId="trend",
        type="strategy.trend_tracker",
        title="TrendTracker",
        config={
            "hmaLen": 20,
            "rsiLen": 14,
            "autoLen": 10,
            "slopeLookback": 2,
            "capFloor": 0.01,
        },
    )
    context = SimpleNamespace(
        variables={"symbol": "MNQ", "timeframe": "5m"},
        workflow=SimpleNamespace(
            execution_profile=SimpleNamespace(symbol="MNQ", timeframe="5m")
        ),
    )

    result = await engine._execute_trend_tracker(  # noqa: SLF001 - contract regression test
        node,
        {"bars": _trend_bars()},
        context,
    )

    assert result["type"] == "decision_result"
    assert result["data"]["symbol"] == "MNQ"
    assert result["data"]["action"] in {"BUY", "SELL", "HOLD"}
    assert isinstance(result["signals"], list)
    assert isinstance(result["runtimeSignals"], list)
