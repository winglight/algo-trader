from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from ati_shared_sdk.common.routing_lifecycle_fixture import (
    generic_routing_lifecycle_fixture_v1,
)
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


@pytest.mark.asyncio
async def test_fill_reconciliation_establishes_and_clears_owner_idempotently() -> None:
    fixture = generic_routing_lifecycle_fixture_v1()
    class Repository:
        def __init__(self) -> None:
            self.calls: list[dict] = []

        async def update_position_group_snapshot(self, _group_id: int, **kwargs):
            self.calls.append(dict(kwargs))
            return None

    repository = Repository()
    service = StrategySpecService(repository=repository)  # type: ignore[arg-type]
    group = {
        "position_group_id": 7,
        "status": "pending",
        "net_quantity": 0.0,
        "realized_pnl": 0.0,
        "metadata": {
            "pendingOwnerRouteKey": "A",
            "pendingRouteEpisodeId": "episode-a",
            "pendingProducerNodeId": "branch-a",
        },
    }
    entry = {
        "orderId": 10,
        "filledQuantity": 1.0,
        "intentType": "ENTRY",
        "positionEffect": "OPEN",
        "side": "BUY",
    }

    group = await service._reconcile_position_group_order_fill(group, entry)
    assert group["status"] == "open"
    assert group["net_quantity"] == 1.0
    assert group["metadata"]["ownerRouteKey"] == "A"

    repeated = await service._reconcile_position_group_order_fill(group, entry)
    assert repeated["net_quantity"] == 1.0
    assert len(repository.calls) == 1

    partial = await service._reconcile_position_group_order_fill(
        repeated,
        {
            "orderId": 11,
            "filledQuantity": 0.5,
            "intentType": "EXIT",
            "positionEffect": "REDUCE",
        },
    )
    assert partial["status"] == "open"
    assert partial["net_quantity"] == 0.5
    assert partial["metadata"]["ownerRouteKey"] == "A"

    closed = await service._reconcile_position_group_order_fill(
        partial,
        {
            "orderId": 11,
            "filledQuantity": 1.0,
            "intentType": "EXIT",
            "positionEffect": "CLOSE",
        },
    )
    assert closed["status"] == "closed"
    assert closed["net_quantity"] == 0.0
    assert closed["metadata"]["ownerRouteKey"] is None
    assert [None, "A", "A", None] == [
        item["positionOwnerRouteKey"] for item in fixture["expected"]
    ]
