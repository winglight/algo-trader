from __future__ import annotations

from types import SimpleNamespace

from src.server.risk import OrderEvaluationResponse
from src.strategy_spec_service.service import StrategySpecService


class _FakeRepository:
    def __init__(self) -> None:
        self.events: list[dict] = []

    async def get_position_group_by_key(self, _key: str):
        return {"position_group_id": 7}

    async def runtime_event_exists(self, **_kwargs):
        return False

    async def record_event(self, **payload):
        self.events.append(payload)

    async def update_position_group_snapshot(self, *_args, **_kwargs):
        return None


class _FakeRiskClient:
    def __init__(self, permitted: bool, reason: str | None = None) -> None:
        self.permitted = permitted
        self.reason = reason
        self.requests = []

    async def evaluate_order(self, payload):
        self.requests.append(payload)
        return OrderEvaluationResponse(permitted=self.permitted, reason=self.reason, events=())


class _FakeOrdersClient:
    def __init__(self) -> None:
        self.intents = []

    async def submit_order_intent(self, payload):
        self.intents.append(payload)
        order = SimpleNamespace(
            id=91,
            filled_quantity=1.0,
            quantity=1.0,
            realized_pnl=None,
            unrealized_pnl=None,
        )
        return SimpleNamespace(order=order)


async def test_runtime_order_is_blocked_when_risk_service_rejects() -> None:
    repository = _FakeRepository()
    risk_client = _FakeRiskClient(False, "Projected position 302.00 exceeds net limit 50.00")
    orders_client = _FakeOrdersClient()
    service = StrategySpecService(
        repository=repository,
        orders_client=orders_client,
        risk_client=risk_client,
    )

    async def _workflow_run(*_args, **_kwargs):
        return SimpleNamespace(
            status="completed",
            error=None,
            output={"signals": [{"action": "buy", "symbol": "SPY", "timestamp": "2026-05-14T12:00:00Z"}]},
        )

    service._workflow_engine.run = _workflow_run  # type: ignore[method-assign]
    service._build_workflow_definition = lambda *_args, **_kwargs: SimpleNamespace(  # type: ignore[method-assign]
        workflow_id="wf-1",
        execution_profile=SimpleNamespace(symbol="SPY", timeframe="1h"),
    )
    service._resolve_signal_node_id = lambda *_args, **_kwargs: "signal_node"  # type: ignore[method-assign]
    service._resolve_runtime_quantity = lambda *_args, **_kwargs: 1.0  # type: ignore[method-assign]
    service._normalize_order_type = lambda *_args, **_kwargs: "market"  # type: ignore[method-assign]
    service._extract_signal_list = lambda output: list(output.get("signals", []))  # type: ignore[method-assign]

    deployment = {
        "deployment_id": 3,
        "package_id": 3,
        "version_id": 3,
        "package_key": "pkg-key",
        "package_name": "Stock Swing Trend Breakout Research",
        "runtime_override": {},
        "symbol_override": "SPY",
    }

    await service._emit_runtime_signal_flow(deployment=deployment, bundle=SimpleNamespace())

    assert len(risk_client.requests) == 1
    assert orders_client.intents == []
    assert any(event["event_name"] == "order.submit_blocked" for event in repository.events)


async def test_runtime_order_intent_carries_strategy_name_for_display() -> None:
    repository = _FakeRepository()
    risk_client = _FakeRiskClient(True)
    orders_client = _FakeOrdersClient()
    service = StrategySpecService(
        repository=repository,
        orders_client=orders_client,
        risk_client=risk_client,
    )

    async def _workflow_run(*_args, **_kwargs):
        return SimpleNamespace(
            status="completed",
            error=None,
            output={"signals": [{"action": "buy", "symbol": "SPY", "timestamp": "2026-05-14T12:00:00Z"}]},
        )

    service._workflow_engine.run = _workflow_run  # type: ignore[method-assign]
    service._build_workflow_definition = lambda *_args, **_kwargs: SimpleNamespace(  # type: ignore[method-assign]
        workflow_id="wf-1",
        execution_profile=SimpleNamespace(symbol="SPY", timeframe="1h"),
    )
    service._resolve_signal_node_id = lambda *_args, **_kwargs: "signal_node"  # type: ignore[method-assign]
    service._resolve_runtime_quantity = lambda *_args, **_kwargs: 1.0  # type: ignore[method-assign]
    service._normalize_order_type = lambda *_args, **_kwargs: "market"  # type: ignore[method-assign]
    service._extract_signal_list = lambda output: list(output.get("signals", []))  # type: ignore[method-assign]

    deployment = {
        "deployment_id": 3,
        "package_id": 3,
        "version_id": 3,
        "package_key": "pkg-key",
        "package_name": "Stock Swing Trend Breakout Research",
        "runtime_override": {},
        "symbol_override": "SPY",
    }

    await service._emit_runtime_signal_flow(deployment=deployment, bundle=SimpleNamespace())

    assert len(orders_client.intents) == 1
    metadata = orders_client.intents[0]["metadata"]
    assert metadata["strategyName"] == "Stock Swing Trend Breakout Research"
