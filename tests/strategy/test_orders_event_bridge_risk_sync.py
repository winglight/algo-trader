import logging
from typing import Any, AsyncIterator

import pytest

from src.risk.strategy_manager import StrategyRiskConfig, StrategyRiskManager
from src.strategy.orders_client import OrdersEventBridge, StrategyOrderExecutor


class _StubPubSub:
    async def listen(self, channel: str) -> AsyncIterator[Any]:  # pragma: no cover - unused
        raise AssertionError("listen should not be invoked in this test")


class _StubPerformanceService:
    def __init__(self) -> None:
        self.refreshed: list[Any] = []

    async def refresh_from_database(self, strategy_id: Any, periods: Any | None = None) -> dict:
        self.refreshed.append(strategy_id)
        return {}


class _RecordingClient:
    def __init__(self) -> None:
        self.submissions: list[Any] = []

    async def submit_order(self, submission: Any) -> dict[str, Any]:
        self.submissions.append(submission)
        return {"id": "test-order", "status": "submitted"}


class _StrategyStub:
    def __init__(self, identifier: int, name: str) -> None:
        self.identifier: int | None = identifier
        self.name = name
        self.description = name
        self.logger = logging.getLogger(f"strategy.{name}")
        self.runtime_telemetry = None
        self.runtime_config = None


@pytest.mark.asyncio
async def test_orders_event_bridge_risk_sync_with_name_only_fill() -> None:
    risk_manager = StrategyRiskManager()
    risk_manager.register_strategy(StrategyRiskConfig(strategy_id=42, max_position=5))

    bridge = OrdersEventBridge(
        _StubPubSub(),
        _StubPerformanceService(),
        status_channel="orders:status",
        fill_channel="orders:fills",
        risk_manager=risk_manager,
    )

    await bridge._handle_status(
        {
            "id": "order-1",
            "strategy_id": 42,
            "strategy_name": "mean-reversion",
            "symbol": "AAPL",
            "side": "BUY",
        }
    )

    await bridge._handle_status(
        {
            "id": "order-1",
            "strategy_name": "mean-reversion",
        }
    )

    await bridge._handle_fill(
        {
            "id": "order-1",
            "fill_delta": 5,
            "fill_price": 101.25,
            "status": "filled",
        }
    )

    state = risk_manager.current_state(42)
    assert state is not None
    assert state["net_position"] == pytest.approx(5.0)
    assert bridge._positions.get("id:42") == pytest.approx(5.0)

    client = _RecordingClient()
    executor = StrategyOrderExecutor(client, risk_manager=risk_manager)
    strategy = _StrategyStub(identifier=42, name="mean-reversion")

    order = {"symbol": "AAPL", "side": "BUY", "quantity": 1}
    await executor.handle_orders(strategy, [order])

    assert not client.submissions, "risk manager should block orders beyond max_position"
