"""BUG-652: legacy open groups never become current inventory."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.strategy_spec_service.current_positions import read_current_positions


def packet(rows=None, revision="r1"):
    return {"schemaVersion": "strategy-positions.v1", "ledgerRevision": revision,
            "positions": rows or []}


def position(**changes):
    return {"positionId": "lot1", "ownerId": "spec-deployment:43", "deploymentId": 43,
            "symbol": "QQQ", "side": "LONG", "quantity": "40", "avgCost": "100",
            "openedAt": "2026-11-12T10:00:00Z", "issues": [], "account": "private",
            **changes}


def read(response, **changes):
    client = SimpleNamespace(get_current_strategy_positions=AsyncMock(return_value=response))
    deployment = {"deployment_id": 43, "symbol_override": "QQQ", **changes}
    return asyncio.run(read_current_positions(client, deployment,
        [{"symbol": "QQQ", "status": "open", "netQuantity": 40}], "r1"))


def test_old_open_group_with_proven_empty_current_projection_is_flat():
    rows, quality = read(packet())
    assert rows == [] and quality["status"] == "AVAILABLE"


def test_only_current_owner_lots_and_no_sensitive_fields():
    rows, quality = read(packet([position(), position(ownerId="spec-deployment:7", deploymentId=7)]))
    assert len(rows) == 1 and rows[0]["quantity"] == "40"
    assert "account" not in rows[0] and quality["status"] == "AVAILABLE"


@pytest.mark.parametrize("row", [position(issues=["MISSING_OPENING_LOT"]),
    position(quantity="NaN"), position(quantity="0"), position(side="UNKNOWN"),
    position(deploymentId=7), position(symbol="MNQ"), position(avgCost="Infinity")])
def test_incomplete_lot_never_falls_back_to_legacy_or_empty(row):
    rows, quality = read(packet([row]))
    assert rows is None and quality["status"] == "UNAVAILABLE"


def test_revision_change_is_unknown_not_flat():
    assert read(packet(revision="r2"))[0] is None


def test_missing_sdk_capability_is_unknown():
    rows, quality = asyncio.run(read_current_positions(None, {"deployment_id":43}, [], "r1"))
    assert rows is None and quality["status"] == "UNAVAILABLE"


def test_source_failure_is_not_flat():
    client = SimpleNamespace(get_current_strategy_positions=AsyncMock(side_effect=RuntimeError("private")))
    rows, quality = asyncio.run(read_current_positions(client,
        {"deployment_id":43,"symbol_override":"QQQ"}, [], "r1"))
    assert rows is None and "private" not in str(quality)


def test_all_symbols_are_read_and_another_owner_never_becomes_this_strategy():
    client = SimpleNamespace(get_current_strategy_positions=AsyncMock(return_value=packet()))
    asyncio.run(read_current_positions(client, {"deployment_id":43,
        "subscription_bindings":[{"symbol":"MNQ"}]}, [{"symbol":"QQQ"}], "r1"))
    assert {call.args[0] for call in client.get_current_strategy_positions.await_args_list} == {"MNQ","QQQ"}


def test_cancellation_joins_inflight_readers():
    async def run():
        started = asyncio.Event()
        finished = asyncio.Event()
        async def slow(symbol):
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                finished.set()
        task = asyncio.create_task(read_current_positions(
            SimpleNamespace(get_current_strategy_positions=slow),
            {"deployment_id":43,"symbol_override":"QQQ"}, [], "r1"))
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert finished.is_set()
    asyncio.run(run())


def test_detail_preserves_legacy_history_but_publishes_verified_current_flat():
    from src.strategy_spec_service.service import StrategySpecService
    from tests.orders.performance_fixtures import performance_client
    from tests.strategy_spec_service.test_performance_detail import _PerformanceRepository
    class Repository(_PerformanceRepository):
        async def list_position_groups(self, **kwargs):
            return [{"positionGroupId": 99, "symbol": "QQQ", "status": "open", "netQuantity": 40}]
    async def run():
        repo = Repository()
        client = performance_client(repo)
        ledger = await client.get_performance_ledger()
        client.get_current_strategy_positions = AsyncMock(return_value=packet(revision=ledger.revision))
        try:
            detail = await StrategySpecService(repository=repo, orders_client=client).get_deployment_performance(7)
            assert detail.position_groups[0].net_quantity == 40  # history untouched
            assert detail.current_positions == []
            assert detail.current_positions_quality["status"] == "AVAILABLE"
            assert "currentPositions" in detail.model_dump(by_alias=True)
        finally:
            await client.aclose()
    asyncio.run(run())
