import asyncio
import logging
import time
from datetime import datetime, timezone
from decimal import Decimal

from src.strategy.base import StrategyManager
from src.strategy.runner import StrategyRunner
from src.strategy.runtime import DomRuntimeTelemetryService
from src.strategy.orders_client import StrategyOrderExecutor
from src.strategies.dom import DOMSubscriptionStrategy
from src.strategies.templates import DomStructureStrategy
from src.dom.service import DomSnapshot, DomLevel


class _FakeStream:
    def __init__(self, messages):
        self._messages = list(messages)

    def __aiter__(self):
        return self

    async def __anext__(self):
        if not self._messages:
            raise StopAsyncIteration
        return self._messages.pop(0)


class _FakePubSub:
    def __init__(self, messages):
        self._messages = messages
        self.listened_channels = []

    async def listen(self, channel):
        self.listened_channels.append(channel)
        return _FakeStream(self._messages)


def test_dom_subscription_strategy_records_dom_snapshots():
    telemetry = DomRuntimeTelemetryService(clock=lambda: datetime(2024, 1, 1, tzinfo=timezone.utc))
    message_time = datetime(2024, 1, 1, 12, 0, tzinfo=timezone.utc)
    messages = [
        {
            "symbol": "ES",
            "subscription_id": "ES",
            "timestamp": message_time,
            "bids": [{"size": 10}],
            "asks": [{"size": 5}],
        }
    ]
    pubsub = _FakePubSub(messages)
    captured_events = []

    def event_dispatcher(name, payload):
        captured_events.append((name, payload))

    async def scenario():
        strategy = DOMSubscriptionStrategy(name="TestDOM", symbol="ES")
        strategy.identifier = 101
        strategy.set_dependencies(
            pubsub=pubsub,
            event_dispatcher=event_dispatcher,
            runtime_telemetry=telemetry,
        )

        assert strategy.start() is True
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        snapshot = telemetry.snapshot(101)
        assert snapshot["summary"]["processed_count"] == 1
        assert snapshot["summary"]["is_receiving_data"] is True
        assert captured_events
        assert pubsub.listened_channels == ["market.dom-ES"]

        assert strategy.stop() is True
        stopped_snapshot = telemetry.snapshot(101)
        assert stopped_snapshot["summary"]["is_receiving_data"] is False

    asyncio.run(scenario())


def test_order_executor_records_trade_signal():
    telemetry = DomRuntimeTelemetryService(clock=lambda: datetime(2024, 1, 1, tzinfo=timezone.utc))
    telemetry.start_session("dummy-1", subscription_id="sub-1", symbol="ES")

    class DummyOrdersClient:
        async def submit_order(self, submission):
            self.last_submission = submission
            return {"id": "order-1", "status": "accepted"}

    class DummyStrategy:
        def __init__(self):
            self.name = "Dummy"
            self.description = "Dummy"
            self.identifier = "dummy-1"
            self.symbol = "ES"
            self.runtime_telemetry = telemetry
            self.logger = logging.getLogger("strategy.Dummy")
            self.runtime_config = None

    strategy = DummyStrategy()

    executor = StrategyOrderExecutor(DummyOrdersClient())

    async def scenario():
        await executor.handle_orders(
            strategy,
            [
                {
                    "symbol": "ES",
                    "side": "buy",
                    "quantity": 2.0,
                    "client_order_id": "client-1",
                    "command_id": "cmd-1",
                }
            ],
        )

    asyncio.run(scenario())

    snapshot = telemetry.snapshot("dummy-1")
    assert snapshot["summary"]["trade_signals"] == 1

    trade_logs = [entry for entry in snapshot["logs"] if entry["message"] == "Trade signal submitted"]
    assert trade_logs
    details = trade_logs[-1]["details"]
    assert details["side"] == "BUY"
    assert details["quantity"] == 2.0
    assert details["symbol"] == "ES"
    assert details["order_id"] == "order-1"
    assert details["client_order_id"] == "client-1"
    assert details["command_id"] == "cmd-1"
    assert details["request"]["event"] == "strategy.order.submit"
    assert details["response"]["event"] == "strategy.order.submitted"


def test_dom_structure_strategy_emits_telemetry(monkeypatch):
    telemetry = DomRuntimeTelemetryService(clock=lambda: datetime(2024, 1, 1, tzinfo=timezone.utc))

    class _FakeDomService:
        def __init__(self):
            self._listener = None

        def register_listener(self, callback):
            self._listener = callback
            return lambda: None

        async def start(self):
            return None

        async def start_symbol(self, config):
            return None

        async def stop_symbol(self, symbol):
            return None

        def is_running(self):
            return True

    async def scenario():
        dom_service = _FakeDomService()
        strategy = DomStructureStrategy(name="Struct", symbol="ES")
        strategy.identifier = 202
        captured_events: list[tuple[str, dict[str, object]]] = []

        async def event_dispatcher(name, payload):
            captured_events.append((name, payload))

        strategy.set_dependencies(
            dom_service=dom_service,
            runtime_telemetry=telemetry,
            event_dispatcher=event_dispatcher,
        )

        assert strategy.start() is True

        strategy.min_processing_interval = 0.0
        strategy.min_signal_conditions = 1
        strategy.cooldown_seconds = 0.0
        strategy.signal_frequency_seconds = 0.0
        strategy.default_quantity = 1.0
        strategy.breaker_tripped = False

        strategy._extract_mid_price = lambda snapshot: 100.0  # type: ignore[attr-defined]
        strategy._compute_imbalance = lambda snapshot: (1.0, 1.0, 0.0)  # type: ignore[attr-defined]
        strategy._compute_spread = lambda snapshot: 0.25  # type: ignore[attr-defined]
        strategy._update_structure = lambda timestamp, mid_price: None  # type: ignore[attr-defined]
        strategy._structure_extremes = lambda: (99.0, 101.0)  # type: ignore[attr-defined]
        strategy._detect_zone = lambda mid_price, support, resistance: "support"  # type: ignore[attr-defined]
        strategy._trend_score = lambda imbalance, total_bid, total_ask: 1.0  # type: ignore[attr-defined]
        strategy._compute_momentum = lambda mid_price: 0.5  # type: ignore[attr-defined]
        strategy._evaluate_conditions = lambda **kwargs: [True]  # type: ignore[attr-defined]
        strategy._resolve_side = lambda zone, imbalance: "BUY"  # type: ignore[attr-defined]
        strategy._passes_risk = lambda side, quantity: (True, None)  # type: ignore[attr-defined]

        snapshot = DomSnapshot(
            symbol="ES",
            bids=(DomLevel(price=Decimal("100"), size=Decimal("10")),),
            asks=(DomLevel(price=Decimal("100.5"), size=Decimal("8")),),
            received_at=datetime(2024, 1, 1, 12, 0, tzinfo=timezone.utc),
            metadata={"subscription_id": "ES"},
        )

        strategy.active = True
        monkeypatch.setattr(time, "monotonic", lambda: 100.0)

        await strategy._on_dom_snapshot(snapshot)

        telemetry_snapshot = telemetry.snapshot(202)
        assert telemetry_snapshot["summary"]["processed_count"] == 1
        assert telemetry_snapshot["summary"]["threshold_hits"] == 1
        assert telemetry_snapshot["summary"]["buy_signals"] == 1

        logs = telemetry_snapshot["logs"]
        assert any(entry["message"] == "Signal generated" for entry in logs)
        assert captured_events
        dispatch_name, payload = captured_events[0]
        assert dispatch_name == "Struct"
        assert payload["type"] == "dom_structure_signal"
        assert payload["side"] == "BUY"
        assert payload["reason"] == "dom-structure"
        assert payload["symbol"] == "ES"
        assert "timestamp" in payload

        assert strategy.stop() is True

    asyncio.run(scenario())


def test_dom_structure_strategy_logs_risk_reason(monkeypatch):
    telemetry = DomRuntimeTelemetryService(clock=lambda: datetime(2024, 1, 1, tzinfo=timezone.utc))

    class _FakeDomService:
        def __init__(self):
            self._listener = None

        def register_listener(self, callback):
            self._listener = callback
            return lambda: None

        async def start(self):
            return None

        async def start_symbol(self, config):
            return None

        async def stop_symbol(self, symbol):
            return None

        def is_running(self):
            return True

    async def scenario():
        dom_service = _FakeDomService()
        strategy = DomStructureStrategy(name="Struct", symbol="ES")
        strategy.identifier = 404
        captured_events: list[tuple[str, dict[str, object]]] = []

        async def event_dispatcher(name, payload):
            captured_events.append((name, payload))

        strategy.set_dependencies(
            dom_service=dom_service,
            runtime_telemetry=telemetry,
            event_dispatcher=event_dispatcher,
        )

        assert strategy.start() is True

        strategy.min_processing_interval = 0.0
        strategy.min_signal_conditions = 1
        strategy.cooldown_seconds = 0.0
        strategy.signal_frequency_seconds = 0.0
        strategy.default_quantity = 1.0
        strategy.breaker_tripped = False

        strategy._extract_mid_price = lambda snapshot: 100.0  # type: ignore[attr-defined]
        strategy._compute_imbalance = lambda snapshot: (1.0, 1.0, 0.0)  # type: ignore[attr-defined]
        strategy._compute_spread = lambda snapshot: 0.25  # type: ignore[attr-defined]
        strategy._update_structure = lambda timestamp, mid_price: None  # type: ignore[attr-defined]
        strategy._structure_extremes = lambda: (99.0, 101.0)  # type: ignore[attr-defined]
        strategy._detect_zone = lambda mid_price, support, resistance: "support"  # type: ignore[attr-defined]
        strategy._trend_score = lambda imbalance, total_bid, total_ask: 1.0  # type: ignore[attr-defined]
        strategy._compute_momentum = lambda mid_price: 0.5  # type: ignore[attr-defined]
        strategy._evaluate_conditions = lambda **kwargs: [True]  # type: ignore[attr-defined]
        strategy._resolve_side = lambda zone, imbalance: "BUY"  # type: ignore[attr-defined]
        strategy._passes_risk = lambda side, quantity: (False, "Position limit reached")  # type: ignore[attr-defined]

        snapshot = DomSnapshot(
            symbol="ES",
            bids=(DomLevel(price=Decimal("100"), size=Decimal("10")),),
            asks=(DomLevel(price=Decimal("100.5"), size=Decimal("8")),),
            received_at=datetime(2024, 1, 1, 12, 0, tzinfo=timezone.utc),
            metadata={"subscription_id": "ES"},
        )

        strategy.active = True
        monkeypatch.setattr(time, "monotonic", lambda: 100.0)

        await strategy._on_dom_snapshot(snapshot)

        telemetry_snapshot = telemetry.snapshot(404)
        blocked_logs = [
            entry
            for entry in telemetry_snapshot["logs"]
            if entry["message"].startswith("Signal blocked by risk controls")
        ]
        assert blocked_logs
        blocked_entry = blocked_logs[-1]
        assert blocked_entry["message"].endswith("Position limit reached")
        details = blocked_entry.get("details") or {}
        assert details.get("risk_reason") == "Position limit reached"
        assert not captured_events

        assert strategy.stop() is True

    asyncio.run(scenario())


def test_dom_structure_strategy_dispatches_runner_orders(monkeypatch):
    telemetry = DomRuntimeTelemetryService(clock=lambda: datetime(2024, 1, 1, tzinfo=timezone.utc))

    class _FakeDomService:
        def __init__(self):
            self._listener = None

        def register_listener(self, callback):
            self._listener = callback
            return lambda: None

        async def start(self):
            return None

        async def start_symbol(self, config):
            return None

        async def stop_symbol(self, symbol):
            return None

        def is_running(self):
            return True

    async def scenario():
        dom_service = _FakeDomService()
        strategy = DomStructureStrategy(name="Struct", symbol="ES")
        strategy.identifier = 303
        strategy.set_dependencies(dom_service=dom_service, runtime_telemetry=telemetry)

        manager = StrategyManager()
        manager.register(strategy)

        captured_events: list[tuple[str, dict[str, object]]] = []
        captured_orders: list[tuple[str, list[dict[str, object]]]] = []

        async def order_handler(active_strategy, orders):
            captured_orders.append((active_strategy.name, list(orders)))

        runner = StrategyRunner(manager, order_handler=order_handler)

        async def dispatch(name, payload):
            captured_events.append((name, payload))
            await runner.dispatch_market_event(name, payload)

        manager.set_shared_dependencies(event_dispatcher=dispatch)

        strategy.min_processing_interval = 0.0
        strategy.min_signal_conditions = 1
        strategy.cooldown_seconds = 0.0
        strategy.signal_frequency_seconds = 0.0
        strategy.default_quantity = 1.0
        strategy.breaker_tripped = False

        strategy._extract_mid_price = lambda snapshot: 100.0  # type: ignore[attr-defined]
        strategy._compute_imbalance = lambda snapshot: (1.0, 1.0, 0.0)  # type: ignore[attr-defined]
        strategy._compute_spread = lambda snapshot: 0.25  # type: ignore[attr-defined]
        strategy._update_structure = lambda timestamp, mid_price: None  # type: ignore[attr-defined]
        strategy._structure_extremes = lambda: (99.0, 101.0)  # type: ignore[attr-defined]
        strategy._detect_zone = lambda mid_price, support, resistance: "support"  # type: ignore[attr-defined]
        strategy._trend_score = lambda imbalance, total_bid, total_ask: 1.0  # type: ignore[attr-defined]
        strategy._compute_momentum = lambda mid_price: 0.5  # type: ignore[attr-defined]
        strategy._evaluate_conditions = lambda **kwargs: [True]  # type: ignore[attr-defined]
        strategy._resolve_side = lambda zone, imbalance: "BUY"  # type: ignore[attr-defined]
        strategy._passes_risk = lambda side, quantity: (True, None)  # type: ignore[attr-defined]

        monkeypatch.setattr(time, "monotonic", lambda: 100.0)

        await runner.start_strategy("Struct", ignore_schedule=True)

        try:
            snapshot = DomSnapshot(
                symbol="ES",
                bids=(DomLevel(price=Decimal("100"), size=Decimal("10")),),
                asks=(DomLevel(price=Decimal("100.5"), size=Decimal("8")),),
                received_at=datetime(2024, 1, 1, 12, 0, tzinfo=timezone.utc),
                metadata={"subscription_id": "ES"},
            )

            assert dom_service._listener is not None
            await dom_service._listener(snapshot)

            await asyncio.sleep(0)
            await asyncio.sleep(0)

            assert captured_events
            assert captured_orders
            assert captured_orders[0][0] == "Struct"
            assert captured_orders[0][1][0]["side"] == "BUY"
            assert captured_orders[0][1][0]["reason"] == "dom-structure"
        finally:
            await runner.stop_strategy("Struct")
            await runner.shutdown()

    asyncio.run(scenario())
