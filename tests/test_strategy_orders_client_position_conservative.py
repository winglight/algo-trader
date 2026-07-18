from __future__ import annotations

from types import SimpleNamespace

import pytest

from ati_shared_sdk.common.orders import OrderSide
from src.risk.strategy_manager import StrategyRiskDecision
from src.risk.strategy_manager import StrategyRiskConfig, StrategyRiskManager
from src.strategy.base import BaseStrategy
from src.strategy.orders_client import (
    AsyncOrdersClient,
    OrderSubmissionRequest,
    StrategyOrderExecutor,
)
from src.strategy.runtime import DomRuntimeTelemetryService


class _DummyRiskManager:
    def __init__(self, net_position: float) -> None:
        self._state = {"net_position": net_position, "realized_pnl": 0.0, "unrealized_pnl": 0.0}
        self.last_request = None

    def current_state(self, _strategy_id):
        return dict(self._state)

    def assess_order(self, _strategy_id, request):
        self.last_request = request
        return StrategyRiskDecision(permitted=True)


@pytest.mark.asyncio
async def test_risk_state_position_wins_when_snapshot_and_provider_underestimate() -> None:
    strategy = BaseStrategy(name="Dom1")
    strategy.identifier = 1
    risk_manager = _DummyRiskManager(net_position=1.0)

    async def _provider(_strategy_key, _symbol):
        return 0.0

    def _snapshot_lookup(_strategy_key, _symbol):
        return 0.0

    executor = StrategyOrderExecutor(
        AsyncOrdersClient("http://127.0.0.1:8101"),
        risk_manager=risk_manager,
        position_provider=_provider,
        position_snapshot_lookup=_snapshot_lookup,
    )
    submission = OrderSubmissionRequest(symbol="M2K", side=OrderSide.BUY, quantity=1.0)

    permitted, reason = await executor._passes_risk(
        strategy,
        submission,
        {"symbol": "M2K", "side": "BUY", "quantity": 1.0},
    )

    assert permitted is True
    assert reason is None
    assert risk_manager.last_request is not None
    assert risk_manager.last_request.current_position == 1.0
    assert risk_manager.last_request.position_source == "risk_state"


@pytest.mark.asyncio
async def test_snapshot_position_used_when_it_is_more_conservative_than_risk_state() -> None:
    strategy = BaseStrategy(name="Dom1")
    strategy.identifier = 1
    risk_manager = _DummyRiskManager(net_position=1.0)

    def _snapshot_lookup(_strategy_key, _symbol):
        return 2.0

    executor = StrategyOrderExecutor(
        AsyncOrdersClient("http://127.0.0.1:8101"),
        risk_manager=risk_manager,
        position_snapshot_lookup=_snapshot_lookup,
    )
    submission = OrderSubmissionRequest(symbol="M2K", side=OrderSide.BUY, quantity=1.0)

    permitted, reason = await executor._passes_risk(
        strategy,
        submission,
        {"symbol": "M2K", "side": "BUY", "quantity": 1.0},
    )

    assert permitted is True
    assert reason is None
    assert risk_manager.last_request is not None
    assert risk_manager.last_request.current_position == 2.0
    assert risk_manager.last_request.position_source == "account_snapshot"


def test_log_telemetry_event_falls_back_to_strategy_name_when_identifier_session_missing() -> None:
    telemetry = DomRuntimeTelemetryService()
    strategy = SimpleNamespace(
        name="PairMnqNvda",
        identifier=13,
        runtime_telemetry=telemetry,
    )
    telemetry.start_session(strategy.name)
    executor = StrategyOrderExecutor(AsyncOrdersClient("http://127.0.0.1:8101"))

    executor._log_telemetry_event(
        strategy,
        "strategy.order.submitted",
        level="INFO",
        tone="positive",
        details={"order": {"symbol": "MNQ"}},
        telemetry=telemetry,
        strategy_id=strategy.identifier,
    )

    snapshot = telemetry.snapshot(strategy.name)
    assert any(
        entry["message"] == "strategy.order.submitted"
        for entry in snapshot["logs"]
        if isinstance(entry, dict)
    )


def test_risk_evaluation_summary_is_recorded_in_runtime_telemetry() -> None:
    telemetry = DomRuntimeTelemetryService()
    strategy = SimpleNamespace(
        name="Mrs",
        identifier=3,
        runtime_telemetry=telemetry,
        logger=SimpleNamespace(info=lambda *args, **kwargs: None),
    )
    telemetry.start_session(strategy.name)
    executor = StrategyOrderExecutor(AsyncOrdersClient("http://127.0.0.1:8101"))

    executor._log_risk_evaluation(
        strategy,  # type: ignore[arg-type]
        permitted=True,
        reason=None,
        order={"symbol": "MES", "side": "BUY", "quantity": 1.0},
        current_position=0.0,
        risk_checks={"strategy_risk_manager": {"decision": "permitted"}},
    )

    snapshot = telemetry.snapshot(strategy.name)
    latest = snapshot["logs"][-1]
    assert latest["message"].startswith("Risk evaluation summary (permitted)")
    assert latest["details"]["risk_status"] == "permitted"
    assert latest["details"]["risk_checks"]["strategy_risk_manager"]["decision"] == "permitted"


@pytest.mark.asyncio
async def test_local_strategy_position_limit_blocks_before_remote_evaluator() -> None:
    strategy = BaseStrategy(name="Stock Swing Trend Breakout Research")
    strategy.identifier = 20
    risk_manager = StrategyRiskManager()
    risk_manager.register_strategy(
        StrategyRiskConfig(
            strategy_id=20,
            max_position=100.0,
            max_trade_quantity=50.0,
        )
    )

    evaluator_calls: list[tuple[str, str, float]] = []

    async def _risk_evaluator(strategy_id: str, submission: OrderSubmissionRequest):
        evaluator_calls.append((strategy_id, submission.symbol, submission.quantity))
        return SimpleNamespace(permitted=True, reason=None, events=())

    def _snapshot_lookup(_strategy_key, _symbol):
        return 101.0

    executor = StrategyOrderExecutor(
        AsyncOrdersClient("http://127.0.0.1:8101"),
        risk_manager=risk_manager,
        risk_evaluator=_risk_evaluator,
        position_snapshot_lookup=_snapshot_lookup,
    )
    submission = OrderSubmissionRequest(symbol="SPY", side=OrderSide.BUY, quantity=50.0)

    permitted, reason = await executor._passes_risk(
        strategy,
        submission,
        {"symbol": "SPY", "side": "BUY", "quantity": 50.0},
    )

    assert permitted is False
    assert reason == "Projected position 151.0000 exceeds limit 100.0000"
    assert evaluator_calls == []
