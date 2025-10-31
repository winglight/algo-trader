import logging
from typing import Any, AsyncIterator

import pytest

from src.risk.strategy_manager import StrategyRiskConfig, StrategyRiskManager
from src.strategy.base import BaseStrategy
from src.strategy.orders_client import OrdersEventBridge, StrategyOrderExecutor
from src.strategy.resources import StrategyServiceResources
from src.strategy.runner import StrategyRunner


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


class _StopRecordingHandler:
    def __init__(self) -> None:
        self.calls: list[tuple[Any, str, str]] = []

    async def trigger_stop(
        self, strategy_id: Any, symbol: str, reason: str
    ) -> None:
        self.calls.append((strategy_id, symbol, reason))


class _StrategyStub:
    def __init__(self, identifier: int, name: str) -> None:
        self.identifier: int | None = identifier
        self.name = name
        self.description = name
        self.logger = logging.getLogger(f"strategy.{name}")
        self.runtime_telemetry = None
        self.runtime_config = None


class _LifecycleStrategy(BaseStrategy):
    def __init__(self, name: str, identifier: Any | None = None) -> None:
        super().__init__(name)
        self.symbol = "AAPL"
        if identifier is not None:
            self.identifier = identifier

    async def on_market_event(self, event: Any) -> None:  # pragma: no cover - test stub
        return

    async def generate_orders(self) -> list[Any]:  # pragma: no cover - test stub
        return []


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


@pytest.mark.asyncio
async def test_orders_event_bridge_risk_sync_with_string_strategy_identifier() -> None:
    risk_manager = StrategyRiskManager()
    risk_manager.register_strategy(StrategyRiskConfig(strategy_id=7, max_position=2))

    bridge = OrdersEventBridge(
        _StubPubSub(),
        _StubPerformanceService(),
        status_channel="orders:status",
        fill_channel="orders:fills",
        risk_manager=risk_manager,
    )

    await bridge._handle_status(
        {
            "id": "order-2",
            "strategy": "7",
            "symbol": "AAPL",
            "side": "BUY",
        }
    )

    info = bridge._orders_by_id.get("order-2")
    assert info is not None
    assert info.get("strategy_record_id") == 7
    assert info.get("strategy_id") == 7

    await bridge._handle_fill(
        {
            "id": "order-2",
            "fill_delta": 2,
            "fill_price": 120.5,
            "status": "filled",
        }
    )

    state = risk_manager.current_state(7)
    assert state is not None
    assert state["net_position"] == pytest.approx(2.0)
    assert bridge._positions.get("id:7") == pytest.approx(2.0)

    client = _RecordingClient()
    executor = StrategyOrderExecutor(client, risk_manager=risk_manager)
    strategy = _StrategyStub(identifier=7, name="mean-reversion")

    order = {"symbol": "AAPL", "side": "BUY", "quantity": 1}
    await executor.handle_orders(strategy, [order])

    assert not client.submissions, "risk manager should block orders beyond max_position"


@pytest.mark.asyncio
async def test_scanner_child_fill_updates_parent_and_child_positions() -> None:
    risk_manager = StrategyRiskManager()
    parent_id = 500
    child_id = 501
    risk_manager.register_strategy(StrategyRiskConfig(strategy_id=parent_id, max_position=1))
    risk_manager.inherit_strategy(child_id, parent_id)

    bridge = OrdersEventBridge(
        _StubPubSub(),
        _StubPerformanceService(),
        status_channel="orders:status",
        fill_channel="orders:fills",
        risk_manager=risk_manager,
    )

    await bridge._handle_status(
        {
            "id": "order-scan-1",
            "strategy_id": child_id,
            "strategy_name": "scanner-child",
            "metrics_owner_id": parent_id,
            "symbol": "TSLA",
            "side": "BUY",
        }
    )

    await bridge._handle_fill(
        {
            "id": "order-scan-1",
            "fill_delta": 1,
            "fill_price": 210.5,
            "status": "filled",
        }
    )

    parent_state = risk_manager.current_state(parent_id)
    child_state = risk_manager.current_state(child_id)
    assert parent_state is not None
    assert child_state is not None
    assert parent_state["net_position"] == pytest.approx(1.0)
    assert child_state["net_position"] == pytest.approx(1.0)
    assert bridge._positions.get("id:500") == pytest.approx(1.0)
    assert bridge._positions.get("id:501") == pytest.approx(1.0)

    client = _RecordingClient()
    executor = StrategyOrderExecutor(client, risk_manager=risk_manager)
    strategy = _StrategyStub(identifier=child_id, name="scanner-child")
    strategy.metrics_owner_id = parent_id

    order = {"symbol": "TSLA", "side": "BUY", "quantity": 1}
    await executor.handle_orders(strategy, [order])

    assert not client.submissions, "child strategy orders should be blocked once max_position reached"


@pytest.mark.asyncio
async def test_runner_stop_suspends_risk_manager_when_positions_continue() -> None:
    resources = StrategyServiceResources()
    risk_manager = StrategyRiskManager()
    handler = _StopRecordingHandler()
    risk_manager.set_stop_handler(handler)
    resources.risk_manager = risk_manager
    manager = resources.manager

    strategy_name = "mean-reversion"
    strategy_id = strategy_name
    risk_manager.register_strategy(
        StrategyRiskConfig(strategy_id=strategy_id, max_unrealized_loss=20.0)
    )
    strategy = _LifecycleStrategy(strategy_name, identifier=strategy_id)
    manager.register(strategy)

    runner = StrategyRunner(manager)
    resources.attach_risk_manager_handlers(runner)

    await runner.start_strategy(strategy_name, ignore_schedule=True)
    try:
        await risk_manager.record_execution(
            strategy_id,
            symbol="AAPL",
            net_position=1.0,
            unrealized_pnl=-25.0,
        )
        assert handler.calls == [(strategy_id, "AAPL", "loss_breach")]
        handler.calls.clear()

        await runner.stop_strategy(strategy_name)

        await risk_manager.record_execution(
            strategy_id,
            symbol="AAPL",
            net_position=1.0,
            unrealized_pnl=-30.0,
        )

        assert handler.calls == []

        await runner.start_strategy(strategy_name, ignore_schedule=True)

        await risk_manager.record_execution(
            strategy_id,
            symbol="AAPL",
            net_position=1.0,
            unrealized_pnl=-35.0,
        )

        assert handler.calls == [(strategy_id, "AAPL", "loss_breach")]
    finally:
        await runner.stop_strategy(strategy_name)
