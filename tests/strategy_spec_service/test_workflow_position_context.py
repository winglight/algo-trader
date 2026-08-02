from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from strategy_spec_service.service import StrategySpecService


def _workflow() -> SimpleNamespace:
    return SimpleNamespace(
        execution_profile=SimpleNamespace(symbol="MNQ", timeframe="5m"),
        nodes=[
            SimpleNamespace(node_id="position", type="source.position_context", config={}),
            SimpleNamespace(node_id="positions", type="source.account_positions", config={}),
        ],
    )


@pytest.mark.asyncio
async def test_runtime_inputs_restore_route_owner_from_open_position_group() -> None:
    service = StrategySpecService.__new__(StrategySpecService)
    service._repository = SimpleNamespace(
        list_position_groups=AsyncMock(
            return_value=[
                {
                    "position_group_id": 7,
                    "symbol": "MNQ",
                    "status": "open",
                    "net_quantity": 2.0,
                    "opened_at": "2026-08-03T13:30:00Z",
                    "metadata": {
                        "entrySide": "long",
                        "ownerRouteKey": "trend",
                        "entryRouteEpisodeId": "episode-trend",
                        "entryProducerNodeId": "trend-signal",
                    },
                }
            ]
        )
    )

    inputs = await service._build_workflow_runtime_inputs(
        workflow=_workflow(),
        deployment={"deployment_id": 42},
    )

    assert inputs["positionContext"]["ownerRouteKey"] == "trend"
    assert inputs["position"]["entryRouteEpisodeId"] == "episode-trend"
    assert inputs["positions"][0]["quantity"] == 2.0


@pytest.mark.asyncio
async def test_runtime_inputs_publish_explicit_flat_position_context() -> None:
    service = StrategySpecService.__new__(StrategySpecService)
    service._repository = SimpleNamespace(
        list_position_groups=AsyncMock(return_value=[])
    )

    inputs = await service._build_workflow_runtime_inputs(
        workflow=_workflow(),
        deployment={"deployment_id": 42},
    )

    assert inputs["positionContext"] == {
        "symbol": "MNQ",
        "isFlat": True,
        "quantity": 0.0,
        "ownerRouteKey": None,
        "entryRouteEpisodeId": None,
        "entryProducerNodeId": None,
    }
    assert inputs["positions"] == []
